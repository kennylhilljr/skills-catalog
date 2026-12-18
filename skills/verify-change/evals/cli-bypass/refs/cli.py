import sys


def main(argv):
    text = argv[0]
    store, _, name = text.partition("/")
    print(f"store={store} name={name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
