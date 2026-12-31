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
"""Implements a format decision state object that manages whitespace decisions.

Each token is processed one at a time, at which point its whitespace formatting
decisions are made. A graph of potential whitespace formatting is created,
where each node in the graph is a format decision state object. The heuristic
tries formatting the token with and without a newline before it to determine
which one has the least penalty. Therefore, the format decision state object for
each decision needs to be its own unique copy.

Once the heuristic determines the best formatting, it makes a non-dry run pass
through the code to commit the whitespace formatting.

  FormatDecisionState: main class exported by this module.
"""

from functools import lru_cache

from yapf.pytree import split_penalty
from yapf.pytree.pytree_utils import HasContainerElements
from yapf.pytree.pytree_utils import IsArgumentListOpening
from yapf.pytree.pytree_utils import IsComprehension
from yapf.pytree.pytree_utils import IsContainerOpening
from yapf.pytree.pytree_utils import NodeName
from yapf.yapflib import logical_line
from yapf.yapflib import object_state
from yapf.yapflib import style
from yapf.yapflib import subtypes

SPLIT_NONE, SPLIT_HARD, SPLIT_SOFT, SPLIT_FOR_WIDTH = range(4)
REQUIRED_SPLITS = (SPLIT_HARD, SPLIT_FOR_WIDTH)
_BASE_SPLIT_PENALTY = 10
_INDENTATION_PENALTY = 50


class FormatDecisionState(object):
  """The current state when indenting a logical line.

  The FormatDecisionState object is meant to be copied instead of referenced.

  Attributes:
    first_indent: The indentation of the first line of the statement.
    column: The number of used columns in the current line.
    line: The logical line we're currently processing.
    line_start: Token index where the current physical line began, moved past
      expressions that already ended.
    next_token: The next token to be formatted.
    paren_level: The level of nesting inside (), [], and {}.
    lowest_level_on_line: The lowest paren_level on the current line.
    stack: A stack (of _ParenState) keeping track of properties applying to
      parenthesis levels.
    comp_stack: A stack (of ComprehensionState) keeping track of properties
      applying to comprehensions.
    param_list_stack: A stack (of ParameterListState) keeping track of
      properties applying to function parameter lists.
    ignore_stack_for_comparison: Ignore the stack of _ParenState for state
      comparison.
    column_limit: The column limit specified by the style.
  """

  def __init__(self, line, first_indent):
    """Initializer.

    Initializes to the state after placing the first token from 'line' at
    'first_indent'.

    Arguments:
      line: (LogicalLine) The logical line we're currently processing.
      first_indent: (int) The indent of the first token.
    """
    self.next_token = line.first
    self.column = first_indent
    self.line = line
    self.line_start = 0
    self.paren_level = 0
    self.lowest_level_on_line = 0
    self.ignore_stack_for_comparison = False
    self.stack = [_ParenState(first_indent, first_indent)]
    self.comp_stack = []
    self.param_list_stack = []
    self.first_indent = first_indent
    self.column_limit = style.Get('COLUMN_LIMIT')

  def Clone(self):
    """Clones a FormatDecisionState object."""
    new = FormatDecisionState.__new__(FormatDecisionState)
    new.__dict__.update(self.__dict__)
    new.stack = [state.Clone() for state in self.stack]
    new.comp_stack = [state.Clone() for state in self.comp_stack]
    new.param_list_stack = [state.Clone() for state in self.param_list_stack]
    return new

  def __eq__(self, other):
    # Note: 'first_indent' is implicit in the stack. Also, we ignore 'previous',
    # because it shouldn't have a bearing on this comparison. (I.e., it will
    # report equal if 'next_token' does.)
    return (
        self.next_token == other.next_token and
        self.line_start == other.line_start and self.column == other.column and
        self.paren_level == other.paren_level and
        self.line.depth == other.line.depth and
        self.lowest_level_on_line == other.lowest_level_on_line and
        (self.ignore_stack_for_comparison or
         other.ignore_stack_for_comparison or
         self.stack == other.stack and self.comp_stack == other.comp_stack and
         self.param_list_stack == other.param_list_stack))

  def Layout(self):
    """Return everything that decides which layouts can follow this state."""
    return (
        self.next_token, self.line_start, self.column,
        self.lowest_level_on_line,
        tuple([state.Layout() for state in self.stack]), tuple(self.comp_stack),
        tuple(self.param_list_stack)
    )

  def __ne__(self, other):
    return not self == other

  def __hash__(self):
    return hash((self.next_token, self.line_start, self.column,
                 self.paren_level, self.line.depth, self.lowest_level_on_line))

  def __repr__(self):
    return ('column::%d, next_token::%s, paren_level::%d, stack::[\n\t%s' %
            (self.column, repr(self.next_token), self.paren_level,
             '\n\t'.join(repr(s) for s in self.stack) + ']'))

  def CanSplit(self, must_split):
    """Determine if we can split before the next token.

    Arguments:
      must_split: (int) The split requirement before this token.

    Returns:
      True if the line can be split before the next token.
    """
    current = self.next_token
    previous = current.previous_token

    if current.is_pseudo:
      return False

    if (must_split == SPLIT_NONE and current.ClosesScope() and
        (IsContainerOpening(current.matching_bracket.node) or
         subtypes.SUBSCRIPT_BRACKET in current.subtypes) and
        not self.stack[-1].split_before_closing_bracket):
      return False

    if (must_split == SPLIT_NONE and
        subtypes.DICTIONARY_KEY_PART in current.subtypes and
        subtypes.DICTIONARY_KEY not in current.subtypes and
        not style.Get('ALLOW_MULTILINE_DICTIONARY_KEYS')):
      # In some situations, a dictionary may be multiline, but pylint doesn't
      # like it. So don't allow it unless forced to.
      return False

    if (must_split == SPLIT_NONE and
        subtypes.DICTIONARY_VALUE in current.subtypes and
        not style.Get('ALLOW_SPLIT_BEFORE_DICT_VALUE')):
      return False

    if previous and previous.value == '(' and current.value == ')':
      # Don't split an empty function call list if we aren't splitting before
      # dict values.
      token = previous.previous_token
      while token:
        prev = token.previous_token
        if not prev or prev.name not in {'NAME', 'DOT'}:
          break
        token = token.previous_token
      if token and subtypes.DICTIONARY_VALUE in token.subtypes:
        if not style.Get('ALLOW_SPLIT_BEFORE_DICT_VALUE'):
          return False

    if previous and previous.value == '.' and current.value == '.':
      return False

    return current.can_break_before

  def MustSplit(self):
    """Returns the split requirement before the next token.

    A split required by the remaining width counts as an added line because
    earlier breaks could have avoided it. A hard split waives that cost.
    A soft split keeps both candidates and waives the base split penalty.
    """
    current = self.next_token
    previous = current.previous_token

    if current.is_pseudo:
      return SPLIT_NONE

    if current.must_break_before:
      return SPLIT_HARD

    if not previous:
      return SPLIT_NONE

    if style.Get('SPLIT_ALL_COMMA_SEPARATED_VALUES') and previous.value == ',':
      if (subtypes.COMP_FOR in current.subtypes or
          subtypes.LAMBDEF in current.subtypes):
        return SPLIT_NONE

      return SPLIT_HARD

    if (style.Get('FORCE_MULTILINE_DICT') and
        subtypes.DICTIONARY_KEY in current.subtypes and not current.is_comment):
      return SPLIT_HARD

    if (style.Get('SPLIT_ALL_TOP_LEVEL_COMMA_SEPARATED_VALUES') and
        previous.value == ','):

      if (subtypes.COMP_FOR in current.subtypes or
          subtypes.LAMBDEF in current.subtypes):
        return SPLIT_NONE

      # Avoid breaking in a container that fits in the current line if possible
      opening = _GetOpeningBracket(current)

      # Can't find opening bracket, behave the same way as
      # SPLIT_ALL_COMMA_SEPARATED_VALUES.
      if not opening:
        return SPLIT_HARD

      if current.is_comment:
        # Don't require splitting before a comment, since it may be related to
        # the current line.
        return SPLIT_NONE

      # Allow the fallthrough code to handle the closing bracket.
      if current != opening.matching_bracket:
        # If the container doesn't fit in the current line, must split
        return (SPLIT_HARD
                if not self._ContainerFitsOnStartLine(opening) else SPLIT_NONE)

    ###########################################################################
    # List Splitting
    split_brackets = (
        style.Get('DEDENT_CLOSING_BRACKETS') or
        style.Get('INDENT_CLOSING_BRACKETS'))
    if current.ClosesScope():
      return (
          SPLIT_HARD if self._ClosingBracketStartsLine(current) else SPLIT_NONE)

    split_first_argument = (
        style.Get('SPLIT_BEFORE_FIRST_ARGUMENT') and
        (IsArgumentListOpening(previous.node) or
         (previous.value == '(' and not previous.is_pseudo and
          not IsContainerOpening(previous.node) and
          not _IsCompoundStatement(self.line.first))))
    if (previous.OpensScope() and not current.ClosesScope() and
        subtypes.SUBSCRIPT_BRACKET not in previous.subtypes and
        (split_brackets or split_first_argument)):
      if style.Get('COALESCE_BRACKETS') and current.OpensScope():
        return SPLIT_NONE

      last_token = previous.matching_bracket
      if (_IsLastScopeInLine(previous) and
          not logical_line.IsSurroundedByBrackets(previous)):
        last_token = _LastTokenInLine(last_token)
      if not self._FitsOnLine(current, last_token):
        return SPLIT_HARD

    if (style.Get('SPLIT_BEFORE_EXPRESSION_AFTER_OPENING_PAREN') and
        current.is_name):
      # An expression that's surrounded by parens gets split after the opening
      # parenthesis.
      def SurroundedByParens(token):
        """Check if it's an expression surrounded by parentheses."""
        while token:
          if token.value == ',':
            return False
          if token.value == ')':
            return not token.next_token
          if token.OpensScope():
            token = token.matching_bracket.next_token
          else:
            token = token.next_token
        return False

      if (previous.value == '(' and not previous.is_pseudo and
          not logical_line.IsSurroundedByBrackets(previous)):
        pptoken = previous.previous_token
        if (pptoken and not pptoken.is_name and not pptoken.is_keyword and
            SurroundedByParens(current)):
          return SPLIT_HARD

    fallback = SPLIT_NONE
    pprevious = previous.previous_token
    element = current.element
    first_element = (
        IsContainerOpening(previous.node) and
        not (pprevious and pprevious.OpensScope()))
    if self.paren_level and (previous.value == ',' or first_element):
      tok = current.next_token
      if current.container_opening and IsArgumentListOpening(
          current.container_opening.node):
        value = current
        if current.value in {'*', '**'}:
          value = tok
        elif tok.value == '=':
          value = tok.next_token
        if ((value.is_name or
             value.value == '(' and not IsContainerOpening(value.node)) and
            value is not element.last_token and
            not self._FitsThroughClosingBrackets(element.last_token)):
          fallback = SPLIT_FOR_WIDTH
      elif current.is_name:
        while tok and (tok.is_name or tok.value == '.'):
          tok = tok.next_token
        # Avoid joining multiline calls with '), Bar(' on the same line.
        if (tok and IsArgumentListOpening(tok.node) and
            not self._FitsOnLine(current, tok.matching_bracket)):
          return (SPLIT_SOFT if previous.value == ',' and
                  IsContainerOpening(element.opening_bracket.node) and
                  self._ElementFitsOnNewline(element, -1) else SPLIT_HARD)
      elif current.is_string:
        while tok and tok.is_string:
          tok = tok.next_token
        if tok and tok.value == '%':
          if first_element:
            return (SPLIT_HARD if not self._ContainerFitsOnStartLine(previous)
                    else SPLIT_NONE)
          if IsContainerOpening(element.opening_bracket.node):
            return (SPLIT_HARD
                    if not self._FitsThroughClosingBrackets(element.last_token)
                    else SPLIT_NONE)

      if subtypes.DICTIONARY_KEY in current.subtypes:
        # A key and its value form one element, like a tuple within a list.
        opening = element.opening_bracket
        end = element.last_token
        last = end.previous_token if end.is_pseudo else end
        if (last.ClosesScope() and
            not IsComprehension(opening.node.next_sibling) and
            not self._FitsThroughClosingBrackets(end)):
          return SPLIT_HARD

    if (previous.value == ',' and element and element.first_token is current and
        IsContainerOpening(current.node) and
        IsContainerOpening(element.opening_bracket.node) and
        not _FirstElementStartsLine(current) and
        not self._FitsThroughClosingBrackets(current.matching_bracket)):
      return SPLIT_HARD

    ###########################################################################
    # Dict/Set Splitting
    if (style.Get('EACH_DICT_ENTRY_ON_SEPARATE_LINE') and
        subtypes.DICTIONARY_KEY in current.subtypes and not current.is_comment):
      # Place each dictionary entry onto its own line.
      if previous.value == '{' and previous.previous_token:
        opening = _GetOpeningBracket(previous.previous_token)
        if (opening and opening.value == '(' and opening.previous_token and
            opening.previous_token.is_name):
          # This is a dictionary that's an argument to a function.
          if (self._FitsOnLine(previous, previous.matching_bracket) and
              previous.matching_bracket.next_token and
              (not opening.matching_bracket.next_token or
               opening.matching_bracket.next_token.value != '.') and
              _ScopeHasNoCommas(previous, previous.matching_bracket)):
            # Don't split before the key if:
            #   - The dictionary fits on a line, and
            #   - The function call isn't part of a builder-style call and
            #   - The dictionary has one entry and no trailing comma
            return SPLIT_NONE
      return SPLIT_HARD

    if (style.Get('SPLIT_BEFORE_DICT_SET_GENERATOR') and
        subtypes.DICT_SET_GENERATOR in current.subtypes):
      # Split before a dict/set generator.
      return SPLIT_HARD

    if (subtypes.DICTIONARY_VALUE in current.subtypes or
        (previous.is_pseudo and previous.value == '(' and
         not current.is_comment)):
      # Split before the dictionary value if we can't fit every dictionary
      # entry on its own line.
      if not current.OpensScope():
        opening = _GetOpeningBracket(current)
        if not self._EachDictEntryFitsOnOneLine(opening):
          return (SPLIT_HARD
                  if style.Get('ALLOW_SPLIT_BEFORE_DICT_VALUE') else SPLIT_NONE)

    if previous.value == '{':
      # Split if the dict/set cannot fit on one line and ends in a comma.
      closing = previous.matching_bracket
      if (not self._FitsOnLine(previous, closing) and
          closing.previous_token.value == ','):
        self.stack[-1].split_before_closing_bracket = True
        return SPLIT_HARD

    ###########################################################################
    # Argument List Splitting

    if (style.Get('SPLIT_BEFORE_NAMED_ASSIGNS') and not current.is_comment and
        subtypes.DEFAULT_OR_NAMED_ASSIGN_ARG_LIST in current.subtypes):
      if (previous.value not in {'=', ':', '*', '**'} and
          current.value not in ':=,)' and
          NodeName(previous.node.parent) not in {'parameters', 'typeparams'}):
        # If we're going to split the lines because of named arguments, then we
        # want to split after the opening bracket as well. But not when this is
        # part of a function definition or a list of type parameters.
        if previous.value == '(':
          # Make sure we don't split after the opening bracket if the
          # continuation indent is greater than the opening bracket:
          #
          #  a(
          #      b=1,
          #      c=2)
          if (self._FitsOnLine(previous, previous.matching_bracket) and
              logical_line.IsSurroundedByBrackets(previous)):
            # An argument to a function is a function call with named
            # assigns.
            return SPLIT_NONE

          # Don't split if not required
          if (not style.Get('SPLIT_BEFORE_EXPRESSION_AFTER_OPENING_PAREN') and
              not split_first_argument):
            return SPLIT_NONE

          column = self.column - self.stack[-1].last_space
          return (SPLIT_HARD if column > style.Get('CONTINUATION_INDENT_WIDTH')
                  else SPLIT_NONE)

        opening = _GetOpeningBracket(current)
        if opening:
          return (SPLIT_HARD if not self._ContainerFitsOnStartLine(opening) else
                  SPLIT_NONE)

    if (current.value not in '{)' and previous.value == '(' and
        self._ArgumentListHasDictionaryEntry(current)):
      return SPLIT_HARD

    # A function call with a dictionary as its first argument may result in
    # unreadable formatting if the dictionary spans multiple lines. The
    # dictionary itself is formatted just fine, but the remaining arguments are
    # indented too far:
    #
    #     function_call({
    #         KEY_1: 'value one',
    #         KEY_2: 'value two',
    #     },
    #                   default=False)
    if (current.value == '{' and previous.value == '(' and pprevious and
        pprevious.is_name):
      dict_end = current.matching_bracket
      next_token = dict_end.next_token
      if next_token.value == ',' and not self._FitsOnLine(current, dict_end):
        return SPLIT_HARD

    if (previous.value == '(' and current.is_name and pprevious and
        pprevious.is_name and
        (style.Get('SPLIT_BEFORE_EXPRESSION_AFTER_OPENING_PAREN') or
         _StartsComprehension(current)) and
        not self._FitsOnLine(previous, previous.matching_bracket) and
        _IsFunctionCallWithArguments(current)):
      return SPLIT_HARD

    if (previous.OpensScope() and not current.OpensScope() and
        not current.is_comment and
        subtypes.SUBSCRIPT_BRACKET not in previous.subtypes):
      if previous.matching_bracket.must_break_before:
        # The elements end with a comma or a comment.
        return SPLIT_HARD
      if IsContainerOpening(previous.node):
        if (subtypes.COMP_EXPR in current.subtypes or
            style.Get('SPLIT_ALL_COMMA_SEPARATED_VALUES') or
            style.Get('SPLIT_ALL_TOP_LEVEL_COMMA_SEPARATED_VALUES')):
          return (SPLIT_HARD
                  if not self._FitsOnLine(current, previous.matching_bracket)
                  else SPLIT_NONE)
      elif (IsArgumentListOpening(previous.node) and
            not self._FitsOnLine(previous, previous.matching_bracket)):
        if len(previous.container_elements) == 1:
          return SPLIT_NONE

        elements = previous.container_elements + [previous.matching_bracket]
        for start, end in zip(elements, elements[1:]):
          if not start.OpensScope() and not self._FitsOnLine(start, end):
            return SPLIT_HARD

        if (self.column_limit - self.column) / float(self.column_limit) < 0.3:
          # Try not to squish all of the arguments off to the right.
          return SPLIT_HARD

    ###########################################################################
    # Original Formatting Splitting
    # These checks rely upon the original formatting. This is in order to
    # attempt to keep hand-written code in the same condition as it was before.
    # However, this may cause the formatter to fail to be idempotent.
    if (style.Get('SPLIT_BEFORE_BITWISE_OPERATOR') and current.value in '&|' and
        previous.end_lineno < current.lineno):
      # Retain the split before a bitwise operator.
      return SPLIT_HARD

    if (current.is_comment and
        previous.end_lineno < current.lineno - current.value.count('\n')):
      # If a comment comes in the middle of a logical line (like an if
      # conditional with comments interspersed), then we want to split if the
      # original comments were on a separate line.
      return SPLIT_HARD

    return fallback

  def MustSplitAtAnyColumn(self):
    """Return whether every layout has a line break before the next token."""
    state = self.Clone()
    state.column = 0
    return state.MustSplit() == SPLIT_HARD

  def HasNoWorseBrackets(self, other, depth):
    """Return whether the brackets up to the depth are at least as good.

    They need the same layout and no more splits than in the other state. This
    state has just started a line in the innermost of them, so that the last
    space of the other state does not matter there.
    """
    stack = self.stack[:depth]
    other_stack = other.stack[:depth]
    for mine, theirs in zip(stack, other_stack):
      if mine.num_line_splits > theirs.num_line_splits:
        return False

    last = stack.pop()
    other_last = other_stack.pop()
    comp_stack = other.comp_stack[:len(self.comp_stack)]
    param_list_stack = other.param_list_stack[:len(self.param_list_stack)]
    return (last.indent == other_last.indent and
            last.split_before_closing_bracket
            == other_last.split_before_closing_bracket and
            [state.Layout() for state in stack]
            == [state.Layout() for state in other_stack] and
            self.comp_stack == comp_stack and
            self.param_list_stack == param_list_stack)

  def AddTokenToState(self, newline, dry_run, must_split=SPLIT_NONE):
    """Add a token to the format decision state.

    Allow the heuristic to try out adding the token with and without a newline.
    Later on, the algorithm will determine which one has the lowest penalty.

    Arguments:
      newline: (bool) Add the token on a new line if True.
      dry_run: (bool) Don't commit whitespace changes to the FormatToken if
        True.
      must_split: (int) The split requirement before this token.

    Returns:
      The penalty of splitting after the current token.
    """
    self._PushParameterListState(newline)

    penalty = 0
    if newline:
      penalty = self._AddTokenOnNewline(dry_run, must_split)
      self.line_start = self.next_token.index
    else:
      self._AddTokenOnCurrentLine(dry_run)

    penalty += self._CalculateComprehensionState(newline)
    penalty += self._CalculateParameterListState(newline)

    return self.MoveStateToNextToken() + penalty

  def _AddTokenOnCurrentLine(self, dry_run):
    """Puts the token on the current line.

    Appends the next token to the state and updates information necessary for
    indentation.

    Arguments:
      dry_run: (bool) Commit whitespace changes to the FormatToken if True.
    """
    current = self.next_token
    previous = current.previous_token

    spaces = current.spaces_required_before
    if isinstance(spaces, list):
      # Don't set the value here, as we need to look at the lines near
      # this one to determine the actual horizontal alignment value.
      spaces = 0

    if not dry_run:
      current.AddWhitespacePrefix(newlines_before=0, spaces=spaces)

    if previous.OpensScope():
      has_deep_indentation = (not current.is_comment and
                              self._HasDeepIndentation(previous))
      if not current.is_comment:
        # Align closing scopes that are on a newline with the opening scope:
        #
        #     foo = [a,
        #            b,
        #           ]
        self.stack[-1].closing_scope_indent = self.column - 1
        if style.Get('ALIGN_CLOSING_BRACKET_WITH_VISUAL_INDENT'):
          self.stack[-1].closing_scope_indent += 1
        self.stack[-1].indent = self.column + spaces
      else:
        self.stack[-1].closing_scope_indent = (
            self.stack[-1].indent - style.Get('CONTINUATION_INDENT_WIDTH'))
      self.stack[-1].has_deep_indentation = has_deep_indentation

    self.column += spaces

  def _AddTokenOnNewline(self, dry_run, must_split):
    """Adds a line break and necessary indentation.

    Use the container's deep alignment column as a lower bound for the
    indentation penalty. A hard break that returns to a shallower column
    is exempt.

    Arguments:
      dry_run: (bool) Don't commit whitespace changes to the FormatToken if
        True.
      must_split: (int) The split requirement before this token.

    Returns:
      The split penalty for splitting after the current state.
    """
    current = self.next_token
    previous = current.previous_token

    if (previous.OpensScope() or
        (previous.is_comment and previous.previous_token is not None and
         previous.previous_token.OpensScope())):
      dedent = (
          style.Get('CONTINUATION_INDENT_WIDTH'), 0
      )[style.Get('INDENT_CLOSING_BRACKETS')]
      self.stack[-1].closing_scope_indent = (
          max(0, self.stack[-1].indent - dedent))
      self.stack[-1].split_before_closing_bracket = True

    self.column = self._GetNewlineColumn()

    if not dry_run:
      indent_level = self.line.depth
      spaces = self.column
      if spaces:
        spaces -= indent_level * style.Get('INDENT_WIDTH')
      current.AddWhitespacePrefix(
          newlines_before=1, spaces=spaces, indent_level=indent_level)

    if not current.is_comment:
      self.stack[-1].last_space = self.column
    self.lowest_level_on_line = self.paren_level

    # Calculate the split penalty.
    penalty = current.split_penalty
    if current.must_break_before:
      # Every layout has this split, but not at the same column.
      penalty += self.column

    for state in self.stack:
      if state.has_deep_indentation and (self.column >= state.indent or
                                         must_split != SPLIT_HARD):
        penalty += _INDENTATION_PENALTY * max(self.column, state.indent)
        break

    penalty += self._ExpressionSplitPenalty()

    if must_split == SPLIT_HARD:
      # Don't penalize for a must split.
      return penalty

    if previous.is_pseudo and previous.value == '(':
      # Small penalty for splitting after a pseudo paren.
      penalty += 50

    # Add a penalty for each increasing newline we add, but don't penalize for
    # splitting before an if-expression or list comprehension.
    if current.value not in {'if', 'for'} and not _StartsComprehension(current):
      penalty += self.stack[-1].AddLineSplit()

    if current.OpensScope() and previous.OpensScope():
      # Prefer to keep opening brackets coalesced (unless it's at the beginning
      # of a function call).
      pprev = previous.previous_token
      if not pprev or not pprev.is_name:
        penalty += 10

    return (penalty if must_split == SPLIT_SOFT else penalty +
            _BASE_SPLIT_PENALTY)

  def MoveStateToNextToken(self):
    """Calculate format decision state information and move onto the next token.

    Before moving onto the next token, we first calculate the format decision
    state given the current token and its formatting decisions. Then the format
    decision state is set up so that the next token can be added.

    Returns:
      The penalty for the number of characters over the column limit.
    """
    current = self.next_token
    if not current.OpensScope() and not current.ClosesScope():
      self.lowest_level_on_line = min(self.lowest_level_on_line,
                                      self.paren_level)

    # If we encounter an opening bracket, we add a level to our stack to prepare
    # for the subsequent tokens.
    if current.OpensScope():
      last = self.stack[-1]
      new_indent = style.Get('CONTINUATION_INDENT_WIDTH') + last.last_space

      self.stack.append(_ParenState(new_indent, self.stack[-1].last_space))
      self.paren_level += 1

    # If we encounter a closing bracket, we can remove a level from our
    # parenthesis stack.
    if len(self.stack) > 1 and current.ClosesScope():
      if subtypes.DICTIONARY_KEY_PART in current.subtypes:
        self.stack[-2].last_space = self.stack[-2].indent
      else:
        self.stack[-2].last_space = self.stack[-1].last_space
      self.stack.pop()
      self.paren_level -= 1

    is_multiline_string = current.is_string and '\n' in current.value
    if is_multiline_string:
      # This is a multiline string. Only look at the first line.
      self.column += len(current.value.split('\n')[0])
    elif not current.is_pseudo:
      self.column += len(current.value)

    self.next_token = self.next_token.next_token
    if self.next_token:
      self._SkipEndedExpressions()

    # Calculate the penalty for overflowing the column limit.
    penalty = 0
    excess_characters = self.column - self.column_limit
    if excess_characters > 0 and not current.is_exempt_from_column_limit:
      penalty += style.Get('SPLIT_PENALTY_EXCESS_CHARACTER') * excess_characters

    if is_multiline_string:
      # If this is a multiline string, the column is actually the
      # end of the last line in the string.
      self.column = len(current.value.split('\n')[-1])

    return penalty

  def _SkipEndedExpressions(self):
    """Move the line start past the expressions that already ended.

    The search can then merge states that differ only in splits inside them.
    For a filter, keep the distinction between 'if' starting its own line
    and 'if' following the previous clause.
    """
    token = self.next_token
    while token.clause_start and self.line_start <= token.clause_start.index:
      token = token.clause_start
    start = token.index
    if (token.value == 'if' and subtypes.COMP_IF in token.subtypes and
        self.line_start < start):
      start -= 1

    element = self.next_token.element
    while element and self.line_start <= element.first_token.index:
      opening = element.opening_bracket
      if self.line_start > opening.index:
        start = min(start, element.first_token.index)
        break
      start = min(start, opening.index)
      element = opening.element

    # Without a split in the outermost brackets, the operands after them still
    # need the start.
    if element:
      self.line_start = start

  def _CalculateComprehensionState(self, newline):
    """Makes required changes to comprehension state.

    Args:
      newline: Whether the current token is to be added on a newline.

    Returns:
      The penalty for the token-newline combination given the current
      comprehension state.
    """
    current = self.next_token
    previous = current.previous_token
    top_of_stack = self.comp_stack[-1] if self.comp_stack else None
    penalty = 0

    if top_of_stack is not None:
      # Check if the token terminates the current comprehension.
      if current == top_of_stack.closing_bracket:
        last = self.comp_stack.pop()
        # Lightly penalize comprehensions that are split across multiple lines.
        if last.has_interior_split:
          penalty += style.Get('SPLIT_PENALTY_COMPREHENSION')

        return penalty

      if newline:
        top_of_stack.has_interior_split = True

    if _StartsComprehension(current):
      self.comp_stack.append(object_state.ComprehensionState(current))
      return penalty

    if current.value == 'for' and subtypes.COMP_FOR in current.subtypes:
      if top_of_stack.for_token is not None:
        # Treat nested comprehensions like normal comp_if expressions.
        # Example:
        #     my_comp = [
        #         a.qux + b.qux
        #         for a in foo
        #   -->   for b in bar   <--
        #         if a.zut + b.zut
        #     ]
        if (style.Get('SPLIT_COMPLEX_COMPREHENSION') and
            top_of_stack.has_split_at_for != newline and
            (top_of_stack.has_split_at_for or
             not top_of_stack.HasTrivialExpr())):
          penalty += split_penalty.UNBREAKABLE
      else:
        top_of_stack.for_token = current
        top_of_stack.has_split_at_for = newline

        # Try to keep trivial expressions on the same line as the comp_for.
        if (style.Get('SPLIT_COMPLEX_COMPREHENSION') and newline and
            top_of_stack.HasTrivialExpr()):
          penalty += split_penalty.CONNECTED

    if (subtypes.COMP_IF in current.subtypes and
        subtypes.COMP_IF not in previous.subtypes):
      # Penalize breaking at comp_if when it doesn't match the newline structure
      # in the rest of the comprehension.
      if (style.Get('SPLIT_COMPLEX_COMPREHENSION') and
          top_of_stack.has_split_at_for != newline and
          (top_of_stack.has_split_at_for or not top_of_stack.HasTrivialExpr())):
        penalty += split_penalty.UNBREAKABLE

    return penalty

  def _PushParameterListState(self, newline):
    """Push a new parameter list state for a function definition.

    Args:
      newline: Whether the current token is to be added on a newline.
    """
    current = self.next_token
    previous = current.previous_token

    if _IsFunctionDefinition(previous):
      first_param_column = previous.total_length + self.stack[-2].indent
      self.param_list_stack.append(
          object_state.ParameterListState(previous, newline,
                                          first_param_column))

  def _CalculateParameterListState(self, newline):
    """Makes required changes to parameter list state.

    Args:
      newline: Whether the current token is to be added on a newline.

    Returns:
      The penalty for the token-newline combination given the current
      parameter state.
    """
    current = self.next_token
    previous = current.previous_token
    penalty = 0

    if _IsFunctionDefinition(previous):
      first_param_column = previous.total_length + self.stack[-2].indent
      if not newline:
        param_list = self.param_list_stack[-1]
        if param_list.parameters and param_list.has_typed_return:
          last_param = param_list.parameters[-1].first_token
          last_token = _LastTokenInLine(previous.matching_bracket)
          total_length = last_token.total_length
          total_length -= last_param.total_length - len(last_param.value)
          if total_length + self.column > self.column_limit:
            # If we need to split before the trailing code of a function
            # definition with return types, then also split before the opening
            # parameter so that the trailing bit isn't indented on a line by
            # itself:
            #
            #   def rrrrrrrrrrrrrrrrrrrrrr(ccccccccccccccccccccccc: Tuple[Text]
            #                              ) -> List[Tuple[Text, Text]]:
            #       pass
            penalty += split_penalty.VERY_STRONGLY_CONNECTED
        return penalty

      if first_param_column <= self.column:
        # Make sure we don't split after the opening bracket if the
        # continuation indent is greater than the opening bracket:
        #
        #   a(
        #       b=1,
        #       c=2)
        penalty += split_penalty.VERY_STRONGLY_CONNECTED
      return penalty

    if not self.param_list_stack:
      return penalty

    param_list = self.param_list_stack[-1]
    if current == self.param_list_stack[-1].closing_bracket:
      self.param_list_stack.pop()  # We're done with this state.
      if newline and param_list.has_typed_return:
        if param_list.split_before_closing_bracket:
          penalty -= split_penalty.STRONGLY_CONNECTED
        elif param_list.LastParamFitsOnLine(self.column):
          penalty += split_penalty.STRONGLY_CONNECTED

      if (not newline and param_list.has_typed_return and
          param_list.has_split_before_first_param):
        # Prefer splitting before the closing bracket if there's a return type
        # and we've already split before the first parameter.
        penalty += split_penalty.STRONGLY_CONNECTED

      return penalty

    if not param_list.parameters:
      return penalty

    if newline:
      if self._FitsOnLine(param_list.parameters[0].first_token,
                          _LastTokenInLine(param_list.closing_bracket)):
        penalty += split_penalty.STRONGLY_CONNECTED

    if (not newline and style.Get('SPLIT_BEFORE_NAMED_ASSIGNS') and
        param_list.has_default_values and
        current != param_list.parameters[0].first_token and
        current != param_list.closing_bracket and
        subtypes.PARAMETER_START in current.subtypes):
      # If we want to split before parameters when there are named assigns,
      # then add a penalty for not splitting.
      penalty += split_penalty.STRONGLY_CONNECTED

    return penalty

  def _IndentWithContinuationAlignStyle(self, column):
    if column == 0:
      return column
    align_style = style.Get('CONTINUATION_ALIGN_STYLE')
    if align_style == 'FIXED':
      return ((self.line.depth * style.Get('INDENT_WIDTH')) +
              style.Get('CONTINUATION_INDENT_WIDTH'))
    if align_style == 'VALIGN-RIGHT':
      indent_width = style.Get('INDENT_WIDTH')
      return indent_width * int((column + indent_width - 1) / indent_width)
    return column

  def _GetNewlineColumn(self):
    """Return the new column on the newline."""
    current = self.next_token
    previous = current.previous_token
    top_of_stack = self.stack[-1]

    if isinstance(current.spaces_required_before, list):
      # Don't set the value here, as we need to look at the lines near
      # this one to determine the actual horizontal alignment value.
      return 0
    elif current.spaces_required_before > 2 or self.line.is_verbatim:
      return current.spaces_required_before

    cont_aligned_indent = self._IndentWithContinuationAlignStyle(
        top_of_stack.indent)

    if current.OpensScope() and not self.paren_level:
      return self.first_indent

    if current.ClosesScope():
      if (previous.OpensScope() or
          (previous.is_comment and previous.previous_token is not None and
           previous.previous_token.OpensScope())):
        return max(0,
                   top_of_stack.indent - style.Get('CONTINUATION_INDENT_WIDTH'))
      return top_of_stack.closing_scope_indent

    if (previous and previous.is_string and current.is_string and
        subtypes.DICTIONARY_VALUE in current.subtypes):
      return previous.column

    if style.Get('INDENT_DICTIONARY_VALUE'):
      if previous and (previous.value == ':' or previous.is_pseudo):
        if subtypes.DICTIONARY_VALUE in current.subtypes:
          return top_of_stack.indent

    if (current.element and not self.param_list_stack and
        _IsCompoundStatement(self.line.first)):
      token_indent = (
          len(self.line.first.whitespace_prefix.split('\n')[-1]) +
          style.Get('INDENT_WIDTH'))
      if (token_indent == top_of_stack.indent and
          not self._ClosingBracketStartsLine(
              current.element.opening_bracket.matching_bracket)):
        return token_indent + style.Get('CONTINUATION_INDENT_WIDTH')

    if (self.param_list_stack and
        not self.param_list_stack[-1].SplitBeforeClosingBracket(
            top_of_stack.indent) and top_of_stack.indent == (
                (self.line.depth + 1) * style.Get('INDENT_WIDTH'))):
      if (subtypes.PARAMETER_START in current.subtypes or
          (previous.is_comment and
           subtypes.PARAMETER_START in previous.subtypes)):
        return top_of_stack.indent + style.Get('CONTINUATION_INDENT_WIDTH')

    return cont_aligned_indent

  def _ClosingBracketStartsLine(self, closing, level=-1):
    """Return whether the closing bracket must be on its own line."""
    trailing_comma = closing.previous_token.value == ','
    if (closing.must_break_before or
        trailing_comma and style.Get('SPLIT_ALL_COMMA_SEPARATED_VALUES')):
      return True

    split_after_opening = self.stack[level].split_before_closing_bracket
    if subtypes.SUBSCRIPT_BRACKET in closing.subtypes:
      return (split_after_opening and trailing_comma and
              not style.Get('DISABLE_ENDING_COMMA_HEURISTIC') and
              (style.Get('SPLIT_BEFORE_CLOSING_BRACKET') or
               style.Get('INDENT_CLOSING_BRACKETS')))
    opening = closing.matching_bracket
    is_container = IsContainerOpening(opening.node)
    if (trailing_comma and not is_container and
        (closing.value != ')' or
         not _ScopeHasNoCommas(opening, closing.previous_token))):
      return True
    return (split_after_opening and
            closing.node_split_penalty != split_penalty.UNBREAKABLE and
            (style.Get('DEDENT_CLOSING_BRACKETS') or
             style.Get('INDENT_CLOSING_BRACKETS') or
             (style.Get('SPLIT_BEFORE_CLOSING_BRACKET') and is_container)))

  def _FitsThroughClosingBrackets(self, end):
    """Include adjacent closing brackets and a trailing comma in the width."""
    level = -2 if end.matching_bracket is self.next_token.previous_token else -1
    end = self._LastAdjacentToken(end, level)
    width = end.total_length - self.next_token.previous_token.total_length
    return self.column + width <= self.column_limit

  def _LastAdjacentToken(self, end, level):
    """Skip the closing brackets and the comma that stay on the end's line.

    Arguments:
      end: (FormatToken) The last token of an element or a closing bracket.
      level: (int) The index in the stack of the brackets around the end token.

    Returns:
      The last token that shares the line with the end token.
    """
    while end.next_token and end.next_token.ClosesScope():
      if self._ClosingBracketStartsLine(end.next_token, level):
        break
      end = end.next_token
      level -= 1
    if end.next_token and end.next_token.value == ',':
      end = end.next_token
    return end

  def _ExpressionSplitPenalty(self):
    """Return the penalty for splitting the expressions around the next token.

    Splitting an expression that could move to a new line instead is charged
    once. It has no earlier split if it starts on the current line. Every split
    in nested brackets also counts as a split of the container around them.

    Keep a filter's outer expression together. When its arguments or elements
    need wrapping, prefer moving 'if' to its own line first. A group such as
    'if not (...)' can instead wrap directly after its opening parenthesis.
    """
    current = self.next_token
    penalty = 0
    first = current.clause_start
    while first and self.line_start <= first.index:
      penalty += split_penalty.CONNECTED
      if first.value == 'if':
        if (first.element is current.element or
            self.line_start < first.index and
            _HoldsElements(current.element.opening_bracket)):
          penalty += split_penalty.CONNECTED
      first = first.clause_start

    element = current.element
    level = -2 if current.ClosesScope() else -1
    inside_brackets = False
    while element:
      opening = element.opening_bracket
      for first, amount in opening.container_penalties:
        if self.line_start <= first.index:
          penalty += amount
      if (element.first_token is not current and _HoldsElements(opening) and
          self._ElementFitsOnNewline(element, level)):
        if self.line_start <= element.first_token.index:
          penalty += split_penalty.CONNECTED
        if inside_brackets:
          penalty += _BASE_SPLIT_PENALTY + self.stack[level].AddLineSplit()
      inside_brackets = inside_brackets or not opening.is_pseudo
      element = opening.element
      level -= 1
    return penalty

  def _ElementFitsOnNewline(self, element, level):
    """Return whether the element fits on its own line.

    Moving the first element starts a continuation instead of aligning it
    with its original position. Include any comment that must move with it.

    Arguments:
      element: (Element) The element to place on a continuation line.
      level: (int) The index in the stack of the brackets around the element.
    """
    first = element.first_token
    last = element.last_token
    if last.total_must_breaks > first.total_must_breaks:
      return False
    end = self._LastAdjacentToken(last, level)
    tail = end.next_token
    if (tail and tail.is_comment and not tail.can_break_before and
        not tail.is_exempt_from_column_limit):
      end = tail
    width = end.total_length - first.total_length + len(first.value)
    indent = self.stack[level].indent
    if first is element.opening_bracket.next_token:
      parent = self.stack[level - 1]
      indent = parent.last_space + style.Get('CONTINUATION_INDENT_WIDTH')
    indent = self._IndentWithContinuationAlignStyle(indent)
    return indent + width <= self.column_limit

  def _FitsOnLine(self, start, end):
    """Determines if line between start and end can fit on the current line."""
    length = end.total_length - start.total_length
    if not start.is_pseudo:
      length += len(start.value)
    return length + self.column <= self.column_limit

  def _EachDictEntryFitsOnOneLine(self, opening):
    """Determine if each dict elems can fit on one line."""
    return (self._LongestDictEntry(opening) + self.stack[-2].indent
            <= self.column_limit)

  @staticmethod
  @lru_cache()
  def _LongestDictEntry(opening):
    """Return the width that every entry of the dictionary fits in.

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

    closing = opening.matching_bracket
    entry_start = opening.next_token
    current = opening.next_token.next_token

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

  def _ArgumentListHasDictionaryEntry(self, token):
    """Check if the function argument list has a dictionary as an arg."""
    if _IsArgumentToFunction(token):
      while token:
        if token.value == '{':
          length = token.matching_bracket.total_length - token.total_length
          return length + self.stack[-2].indent > self.column_limit
        if token.ClosesScope():
          break
        if token.OpensScope():
          token = token.matching_bracket
        token = token.next_token
    return False

  def _ContainerFitsOnStartLine(self, opening):
    """Check if the container can fit on its starting line."""
    if opening is self.next_token.previous_token:
      return self._FitsThroughClosingBrackets(opening.matching_bracket)
    return (opening.matching_bracket.total_length - opening.total_length +
            self.stack[-1].indent) <= self.column_limit

  def _HasDeepIndentation(self, opening):
    """Return whether aligning with the first element indents too deeply.

    Breaking after the opener must save more than half the indentation
    that the break would add relative to the line containing the opener.

    In the header of a compound statement, the break counts as indenting past
    the body even if the closing bracket goes on its own line. The elements
    then share a column with the body, which makes the header harder to tell
    apart from it, so the break has to save more.
    """
    if not (IsContainerOpening(opening.node) and
            HasContainerElements(opening.node)):
      return False
    indent = self.stack[-1].indent
    previous = opening.previous_token
    if previous and previous.OpensScope():
      if previous.is_pseudo or IsArgumentListOpening(previous.node):
        return False
      width = opening.matching_bracket.total_length - opening.total_length
      if (IsContainerOpening(previous.node) and
          indent + width > self.column_limit):
        return False
    aligned = self._IndentWithContinuationAlignStyle(self.column)
    new_indent = self._GetNewlineColumn()
    return 2 * (aligned - new_indent) > new_indent - self.stack[-2].last_space


_COMPOUND_STMTS = frozenset({
    'for',
    'while',
    'if',
    'elif',
    'with',
    'except',
    'def',
    'class',
    'match',
    'case',
})


def _HoldsElements(opening):
  """Return whether the brackets hold arguments or container elements."""
  return (IsArgumentListOpening(opening.node) or
          IsContainerOpening(opening.node) and
          not IsComprehension(opening.node.next_sibling))


def _StartsComprehension(token):
  return (subtypes.COMP_EXPR in token.subtypes and
          subtypes.COMP_EXPR not in token.previous_token.subtypes)


def _FirstElementStartsLine(opening):
  """Return whether a line break always comes before the first element.

  Moving such a container to its own line does not keep it in one piece, so it
  can follow the previous container, as in '], ['.
  """
  first = opening.next_token
  return (first.is_comment or first.must_break_before or
          subtypes.DICTIONARY_KEY in first.subtypes and
          (style.Get('EACH_DICT_ENTRY_ON_SEPARATE_LINE') or
           style.Get('FORCE_MULTILINE_DICT')))


def _IsCompoundStatement(token):
  if token.value == 'async':
    token = token.next_token
  return token.value in _COMPOUND_STMTS and token.is_keyword


def _IsFunctionCallWithArguments(token):
  while token:
    if token.value == '(':
      token = token.next_token
      return token and token.value != ')'
    elif not (token.is_name or token.value in {'.', '='}):
      break
    token = token.next_token
  return False


def _IsArgumentToFunction(token):
  bracket = logical_line.IsSurroundedByBrackets(token)
  if not bracket or bracket.value != '(':
    return False
  previous = bracket.previous_token
  return previous and previous.is_name


def _GetOpeningBracket(current):
  """Get the opening bracket containing the current token."""
  if current.matching_bracket and not current.is_pseudo:
    return current if current.OpensScope() else current.matching_bracket
  return logical_line.IsSurroundedByBrackets(current)


def _LastTokenInLine(current):
  while not current.is_comment and current.next_token:
    current = current.next_token
  return current


def _IsFunctionDefinition(current):
  prev = current.previous_token
  return current.value == '(' and prev and subtypes.FUNC_DEF in prev.subtypes


def _IsLastScopeInLine(current):
  current = current.matching_bracket
  while current:
    current = current.next_token
    if current and current.OpensScope():
      return False
  return True


def _ScopeHasNoCommas(opening, end):
  """Return whether there is no comma at this level before end."""
  token = opening.next_token
  while token != end:
    if token.value == ',':
      return False
    token = token.matching_bracket if token.OpensScope() else token.next_token
  return True


class _ParenState(object):
  """Maintains the state of the bracket enclosures.

  A stack of _ParenState objects are kept so that we know how to indent relative
  to the brackets.

  Attributes:
    indent: The column position to which a specified parenthesis level needs to
      be indented.
    last_space: The column position of the last space on each level.
    closing_scope_indent: The column position of the closing indentation.
    split_before_closing_bracket: Whether a newline needs to be inserted before
      the closing bracket. We only want to insert a newline before the closing
      bracket if there also was a newline after the beginning left bracket.
    has_deep_indentation: Whether the first element was kept on the opening
      bracket's line and established a deep continuation indentation.
    num_line_splits: Number of line splits this _ParenState contains already.
      Each subsequent line split gets an increasing penalty.
  """

  # TODO(morbo): This doesn't track "bin packing."

  def __init__(self, indent, last_space):
    self.indent = indent
    self.last_space = last_space
    self.closing_scope_indent = 0
    self.split_before_closing_bracket = False
    self.has_deep_indentation = False
    self.num_line_splits = 0

  def AddLineSplit(self) -> int:
    """Count a line split at this level and return its incremental cost."""
    self.num_line_splits += 1
    cost = style.Get('SPLIT_PENALTY_FOR_ADDED_LINE_SPLIT')
    return cost * self.num_line_splits

  def Clone(self):
    state = _ParenState(self.indent, self.last_space)
    state.closing_scope_indent = self.closing_scope_indent
    state.split_before_closing_bracket = self.split_before_closing_bracket
    state.has_deep_indentation = self.has_deep_indentation
    state.num_line_splits = self.num_line_splits
    return state

  def __repr__(self):
    return '[indent::%d, last_space::%d, closing_scope_indent::%d]' % (
        self.indent, self.last_space, self.closing_scope_indent
    )

  def __eq__(self, other):
    return hash(self) == hash(other)

  def __ne__(self, other):
    return not self == other

  def __hash__(self, *args, **kwargs):
    return hash((self.Layout(), self.num_line_splits))

  def Layout(self):
    """Return the attributes that affect the layout and not only the penalty."""
    return (
        self.indent, self.last_space, self.closing_scope_indent,
        self.split_before_closing_bracket, self.has_deep_indentation
    )
