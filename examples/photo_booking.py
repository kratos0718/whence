import sys

PACKAGE_PRICE = {"basic": 15000, "gold": 28000, "royal": 45000}
EXTRA_DAY = 3000
quote_cache = {}


def quote_for(package, days):
    key = package
    if key not in quote_cache:
        quote_cache[key] = PACKAGE_PRICE[package] + EXTRA_DAY * (days - 1)
    return quote_cache[key]


def main():
    for line in sys.stdin.read().splitlines():
        client, package, days = line.split(",")
        price = quote_for(package, int(days))
        print(f"{client}: {package}, {days} day(s), Rs {price}")


main()
