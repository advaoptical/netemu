"""Run by ``jep.Run`` in place of the user's code: ``jep.Run <this file> script|module <path or name> [args...]``.

``jep.Run`` writes every ``:`` of the arguments as a backslash and a colon, does not define ``__file__``, and loses buffered
output when the script ends. This file undoes the first, runs the script or module as ``__main__`` and flushes the output.
"""

import runpy
import sys

mode, target, *arguments = (argument.replace('\\:', ':') for argument in sys.argv[1:])
sys.argv = [target, *arguments]

try:
    if mode == 'module':
        runpy.run_module(target, run_name='__main__', alter_sys=True)

    else:
        runpy.run_path(target, run_name='__main__')

finally:
    sys.stdout.flush()
    sys.stderr.flush()
