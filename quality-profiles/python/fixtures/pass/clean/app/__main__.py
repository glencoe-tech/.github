"""Print three equal shares of a total given in minor units."""

import sys

from app.money import split_minor

if __name__ == "__main__":
    print(split_minor(int(sys.argv[1]), 3))
