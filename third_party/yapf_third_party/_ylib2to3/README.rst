A fork of python's lib2to3 with select features backported from black's blib2to3.

Reasons for forking:

- black's fork of lib2to3 already considers newer features like Structured Pattern matching
- lib2to3 itself is deprecated and no longer getting support

Maintenance moving forward:
- Support for new syntax usually takes changes to ``Grammar.txt`` only. Black's grammar is a good reference, but rules that Python 2 code needs have to stay.
- Black replaced its tokenizer with ``pytokens``. We keep ``pgen2/tokenize.py``: it returns an f-string as a single token, which is what YAPF formats, needs no further dependency and is faster than ``pytokens`` in pure Python.
