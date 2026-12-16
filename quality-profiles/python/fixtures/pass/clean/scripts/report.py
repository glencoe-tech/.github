"""Print each argument on its own line: a script's output is its job."""

import sys


def main(argv: list[str]) -> int:
    """Print the arguments after the program name."""
    for argument in argv[1:]:
        print(argument)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
