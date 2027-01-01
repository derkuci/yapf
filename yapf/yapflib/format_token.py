# Copyright 2015 Google Inc. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Enhanced token information for formatting."""

import keyword
import re
import sys

from yapf_third_party._ylib2to3.pgen2 import token
from yapf_third_party._ylib2to3.pytree import type_repr

from yapf.pytree import pytree_utils
from yapf.yapflib import style
from yapf.yapflib import subtypes

if sys.version_info >= (3, 8):
  from functools import cached_property
else:

  class cached_property:
    """Cache the result on the instance for Python 3.7."""

    def __init__(self, func):
      self.func = func

    def __get__(self, instance, owner):
      if instance is None:
        return self
      value = self.func(instance)
      setattr(instance, self.func.__name__, value)
      return value


CONTINUATION = token.N_TOKENS

_OPENING_BRACKETS = frozenset({'(', '[', '{'})
_CLOSING_BRACKETS = frozenset({')', ']', '}'})

# Names that are keywords only as part of these nodes.
_SOFT_KEYWORDS = {
    'match': 'match_stmt',
    'case': 'case_block',
    'lazy': 'lazy_import',
}


def _TabbedContinuationAlignPadding(spaces, align_style, tab_width):
  """Build padding string for continuation alignment in tabbed indentation.

  Arguments:
    spaces: (int) The number of spaces to place before the token for alignment.
    align_style: (str) The alignment style for continuation lines.
    tab_width: (int) Number of columns of each tab character.

  Returns:
    A padding string for alignment with style specified by align_style option.
  """
  if align_style in ('FIXED', 'VALIGN-RIGHT'):
    if spaces > 0:
      return '\t' * int((spaces + tab_width - 1) / tab_width)
    return ''
  return ' ' * spaces


class FormatToken(object):
  """Enhanced token information for formatting.

  This represents the token plus additional information useful for reformatting
  the code.

  Attributes:
    node: The original token node.
    index: Position of this token in its logical line.
    end_lineno: The number of the line on which this token ends.
    end_column: The column after the last character of this token.
    next_token: The token in the logical line after this token or None if this
      is the last token in the logical line.
    previous_token: The token in the logical line before this token or None if
      this is the first token in the logical line.
    matching_bracket: If a bracket token ('[', '{', or '(') the matching
      bracket.
    parameters: If this and its following tokens make up a parameter list, then
      this is a list of those parameters.
    element: The innermost bracketed element that includes this token, or None
      outside of brackets. A bracket belongs to the element around it, and a
      separating comma to the element before it.
    clause_start: First token of the innermost comprehension iterable or
      filter containing the break before this token, or None. A filter starts
      at its 'if', an iterable at the first token after 'in'.
    container_opening: If the object is in a container, this points to its
      opening bracket.
    container_elements: If this is the start of a container, a list of the
      elements in the container.
    container_penalties: The penalties for the first split inside this container
      as pairs of the start of the expression it belongs to and the amount.
    whitespace_prefix: The prefix for the whitespace.
    spaces_required_before: The number of spaces required before a token. This
      is a lower-bound for the formatter and not a hard requirement. For
      instance, a comment may have n required spaces before it. But the
      formatter won't place n spaces before all comments. Only those that are
      moved to the end of a line of code. The formatter may use different
      spacing when appropriate.
    total_length: The total length of the logical line up to and including
      whitespace and this token. However, this doesn't include the initial
      indentation amount.
    total_must_breaks: The number of required breaks in the logical line up to
      and including the one before this token.
    split_penalty: The penalty for splitting the line before this token.
    can_break_before: True if we're allowed to break before this token.
    must_break_before: True if we're required to break before this token.
    newlines: The number of newlines needed before this token.
  """

  def __init__(self, node, name):
    """Constructor.

    Arguments:
      node: (pytree.Leaf) The node that's being wrapped.
      name: (string) The name of the node.
    """
    self.node = node
    self.index = 0
    self.name = name
    self.type = node.type
    self.column = node.column
    self.lineno = node.lineno
    self.end_lineno, self.end_column = pytree_utils.EndOfLeaf(node)
    self.value = node.value

    if self.is_continuation:
      self.value = node.value.rstrip()

    self.next_token = None
    self.previous_token = None
    self.matching_bracket = None
    self.parameters = []
    self.element = None
    self.clause_start = None
    self.container_opening = None
    self.container_elements = []
    self.container_penalties: list[tuple['FormatToken', int]] = []
    self.whitespace_prefix = ''
    self.total_length = 0
    self.total_must_breaks = 0
    self.split_penalty = 0
    self.can_break_before = False
    self.must_break_before = pytree_utils.GetNodeAnnotation(
        node, pytree_utils.Annotation.MUST_SPLIT, default=False)
    self.newlines = pytree_utils.GetNodeAnnotation(
        node, pytree_utils.Annotation.NEWLINES)
    self.spaces_required_before = 0

    if self.is_comment:
      self.spaces_required_before = style.Get('SPACES_BEFORE_COMMENT')

    stypes = pytree_utils.GetNodeAnnotation(node,
                                            pytree_utils.Annotation.SUBTYPE)
    self.subtypes = {subtypes.NONE} if not stypes else stypes
    self.is_pseudo = hasattr(node, 'is_pseudo') and node.is_pseudo

  @property
  def formatted_whitespace_prefix(self):
    if style.Get('INDENT_BLANK_LINES'):
      without_newlines = self.whitespace_prefix.lstrip('\n')
      height = len(self.whitespace_prefix) - len(without_newlines)
      if height:
        return ('\n' + without_newlines) * height
    return self.whitespace_prefix

  def AddWhitespacePrefix(self, newlines_before, spaces=0, indent_level=0):
    """Register a token's whitespace prefix.

    This is the whitespace that will be output before a token's string.

    Arguments:
      newlines_before: (int) The number of newlines to place before the token.
      spaces: (int) The number of spaces to place before the token.
      indent_level: (int) The indentation level.
    """
    if style.Get('USE_TABS'):
      if newlines_before > 0:
        indent_before = '\t' * indent_level + _TabbedContinuationAlignPadding(
            spaces, style.Get('CONTINUATION_ALIGN_STYLE'),
            style.Get('INDENT_WIDTH'))
      else:
        indent_before = '\t' * indent_level + ' ' * spaces
    else:
      indent_before = (' ' * indent_level * style.Get('INDENT_WIDTH') +
                       ' ' * spaces)

    if self.value.startswith('\\'):
      # Python may use the indentation of a backslash for the line after it.
      indent_before = ''

    if self.is_comment:
      comment_lines = [s.lstrip() for s in pytree_utils.SplitLines(self.value)]
      self.value = ('\n' + indent_before).join(comment_lines)

      # Update our own value since we are changing node value
      self.value = self.value

    if not self.whitespace_prefix:
      self.whitespace_prefix = ('\n' * (self.newlines or newlines_before) +
                                indent_before)
    else:
      self.whitespace_prefix += indent_before

  def AdjustNewlinesBefore(self, newlines_before):
    """Change the number of newlines before this token."""
    self.whitespace_prefix = ('\n' * newlines_before +
                              self.whitespace_prefix.lstrip('\n'))

  def RetainHorizontalSpacing(self, first_column, depth):
    """Retains a token's horizontal spacing."""
    previous = self.previous_token
    if not previous:
      return

    if previous.is_pseudo:
      previous = previous.previous_token
      if not previous:
        return

    cur_lineno = self.lineno
    prev_lineno = previous.end_lineno

    if (cur_lineno != prev_lineno or
        (previous.is_pseudo and previous.value != ')' and
         cur_lineno != previous.previous_token.lineno)):
      self.spaces_required_before = (
          self.column - first_column + depth * style.Get('INDENT_WIDTH'))
      return

    prev_end = previous.end_column
    if previous.is_pseudo and previous.value == ')':
      prev_end = previous.column - 1

    self.spaces_required_before = self.column - prev_end

  def OpensScope(self):
    return self.value in _OPENING_BRACKETS

  def ClosesScope(self):
    return self.value in _CLOSING_BRACKETS

  def AddSubtype(self, subtype):
    self.subtypes.add(subtype)

  def __repr__(self):
    msg = ('FormatToken(name={0}, value={1}, column={2}, lineno={3}, '
           'splitpenalty={4}'.format(
               'DOCSTRING' if self.is_docstring else self.name, self.value,
               self.column, self.lineno, self.split_penalty))
    msg += ', pseudo)' if self.is_pseudo else ')'
    return msg

  @cached_property
  def is_argument_list_opening(self) -> bool:
    """Return whether this token opens arguments, parameters or class bases."""
    return pytree_utils.IsArgumentListOpening(self.node)

  @cached_property
  def is_container_opening(self) -> bool:
    """Return whether this token opens a display or generator expression."""
    return pytree_utils.IsContainerOpening(self.node)

  @cached_property
  def holds_comprehension(self) -> bool:
    """Return whether the bracket contents form a comprehension or generator."""
    return pytree_utils.IsComprehension(self.node.next_sibling)

  @cached_property
  def holds_elements(self) -> bool:
    """Return whether the brackets hold arguments or container elements."""
    return (self.is_argument_list_opening or
            self.is_container_opening and not self.holds_comprehension)

  @cached_property
  def has_container_elements(self) -> bool:
    """Return whether the container holds a comma-separated element list."""
    return pytree_utils.HasContainerElements(self.node)

  @cached_property
  def has_default_values(self) -> bool:
    """Return whether any parameter in this list has a default value."""
    return any(param.has_default_value for param in self.parameters)

  @cached_property
  def last_token_in_line(self) -> 'FormatToken':
    """Return the first comment or the end of the logical line from here."""
    current = self
    while not current.is_comment and current.next_token:
      current = current.next_token
    return current

  @cached_property
  def longest_dict_entry(self) -> int:
    """Return the longest measured entry width, or zero if all are skipped.

    It does not depend on the layout, so that all states share one scan.
    """
    longest = 0

    def PreviousNonCommentToken(tok):
      tok = tok.previous_token
      while tok.is_comment:
        tok = tok.previous_token
      return tok

    def ImplicitStringConcatenation(tok):
      num_strings = 0
      if tok.is_pseudo:
        tok = tok.next_token
      while tok.is_string:
        num_strings += 1
        tok = tok.next_token
      return num_strings > 1

    def DictValueIsContainer(opening, closing):
      """Return true if the dictionary value is a container."""
      if not opening or not closing:
        return False
      colon = opening.previous_token
      while colon:
        if not colon.is_pseudo:
          break
        colon = colon.previous_token
      if not colon or colon.value != ':':
        return False
      key = colon.previous_token
      if not key:
        return False
      return subtypes.DICTIONARY_KEY_PART in key.subtypes

    closing = self.matching_bracket
    entry_start = self.next_token
    current = entry_start.next_token

    while current and current != closing:
      if subtypes.DICT_SET_GENERATOR in current.subtypes:
        break
      if subtypes.DICTIONARY_KEY in current.subtypes:
        prev = PreviousNonCommentToken(current)
        if prev.value == ',':
          prev = PreviousNonCommentToken(prev.previous_token)
        if not DictValueIsContainer(prev.matching_bracket, prev):
          length = prev.total_length - entry_start.total_length
          length += len(entry_start.value)
          # Leave room for the comma after the entry.
          longest = max(longest, length + 1)
        entry_start = current
      if current.OpensScope():
        if ((current.value == '{' or
             (current.is_pseudo and current.next_token.value == '{') and
             subtypes.DICTIONARY_VALUE in current.subtypes) or
            ImplicitStringConcatenation(current)):
          # A dictionary entry that cannot fit on a single line shouldn't matter
          # to this calculation. If it can't fit on a single line, then the
          # opening should be on the same line as the key and the rest on
          # newlines after it. But the other entries should be on single lines
          # if possible.
          if current.matching_bracket:
            current = current.matching_bracket
          while current:
            if current == closing:
              return longest
            if subtypes.DICTIONARY_KEY in current.subtypes:
              entry_start = current
              break
            current = current.next_token
        else:
          current = current.matching_bracket
      else:
        current = current.next_token

    # At this point, current is the closing bracket. Go back one to get the end
    # of the dictionary entry.
    current = PreviousNonCommentToken(current)
    length = current.total_length - entry_start.total_length
    length += len(entry_start.value)
    return max(longest, length)

  @property
  def node_split_penalty(self):
    """Split penalty attached to the pytree node of this token."""
    return pytree_utils.GetNodeAnnotation(
        self.node, pytree_utils.Annotation.SPLIT_PENALTY, default=0)

  @property
  def is_binary_op(self):
    """Token is a binary operator."""
    return subtypes.BINARY_OPERATOR in self.subtypes

  @property
  def is_arithmetic_op(self):
    """Token is an arithmetic operator."""
    return self.value in {
        '+',  # Add
        '-',  # Subtract
        '*',  # Multiply
        '@',  # Matrix Multiply
        '/',  # Divide
        '//',  # Floor Divide
        '%',  # Modulo
        '<<',  # Left Shift
        '>>',  # Right Shift
        '|',  # Bitwise Or
        '&',  # Bitwise Add
        '^',  # Bitwise Xor
        '**',  # Power
    }

  @property
  def is_simple_expr(self):
    """Token is an operator in a simple expression."""
    return subtypes.SIMPLE_EXPRESSION in self.subtypes

  @property
  def is_subscript_colon(self):
    """Token is a subscript colon."""
    return subtypes.SUBSCRIPT_COLON in self.subtypes

  @property
  def is_comment(self):
    return self.type == token.COMMENT

  @property
  def is_continuation(self):
    return self.type == CONTINUATION

  @property
  def is_keyword(self):
    return keyword.iskeyword(self.value) or (
        self.value in _SOFT_KEYWORDS and self.node.parent is not None and
        type_repr(self.node.parent.type) == _SOFT_KEYWORDS[self.value])

  @property
  def is_name(self):
    return self.type == token.NAME and not self.is_keyword

  @property
  def is_number(self):
    return self.type == token.NUMBER

  @property
  def is_string(self):
    return self.type == token.STRING

  @property
  def is_triple_quoted_string(self):
    """Token is a string in triple quotes, on one or more lines."""
    return self.is_string and self.value.endswith(('"""', "'''"))

  @property
  def is_docstring(self):
    return self.is_string and self.previous_token is None

  @property
  def is_pylint_comment(self):
    return self.is_comment and re.match(r'#.*\bpylint:\s*(disable|enable)=',
                                        self.value)

  @property
  def is_pytype_comment(self):
    return self.is_comment and re.match(r'#.*\bpytype:\s*(disable|enable)=',
                                        self.value)

  @property
  def is_copybara_comment(self):
    return self.is_comment and re.match(
        r'#.*\bcopybara:\s*(strip|insert|replace)', self.value)

  @property
  def is_exempt_from_column_limit(self) -> bool:
    """Return whether this comment is ignored when measuring line width."""
    return bool(self.is_pylint_comment or self.is_pytype_comment or
                self.is_copybara_comment)
