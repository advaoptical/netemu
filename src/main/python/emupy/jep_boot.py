"""Run by ``jep.Run`` in place of the user's script: ``jep.Run <this file> <script> [args...]``.

``jep.Run`` writes every ``:`` of the arguments as a backslash and a colon, does not define ``__file__``, and loses buffered
output when the script ends. This file undoes the first, runs the script as ``__main__`` and flushes the output.
"""

import runpy
import sys

script, *arguments = (argument.replace('\\:', ':') for argument in sys.argv[1:])
sys.argv = [script, *arguments]

try:
    runpy.run_path(script, run_name='__main__')

finally:
    sys.stdout.flush()
    sys.stderr.flush()
