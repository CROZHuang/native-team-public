"""`python -m native_team`: the same commands without the console-script launcher.

On Windows, long-running processes started this way leave native-team.exe free, so
`native-team update` can replace it while they keep running.
"""

from .cli import main

main()
