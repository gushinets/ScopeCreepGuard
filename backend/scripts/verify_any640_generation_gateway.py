"""Production gateway: the retired generation surface stays closed without provider calls."""

from verify_any640_auth_gateway import main

if __name__ == "__main__":
    raise SystemExit(main(generation=True))
