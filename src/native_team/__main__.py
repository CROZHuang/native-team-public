"""`python -m native_team`: the same commands without the console-script launcher.

On Windows, `native-team update` must run this way: an update started from
native-team.exe cannot replace the launcher that is running it.
"""

from .cli import main

if __name__ == "__main__":
    main()
