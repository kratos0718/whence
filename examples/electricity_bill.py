import sys

SETTINGS = {"due_day": "9", "fee_per_day": "10"}
FIXED_FEE = 50


def bill_amount(units, paid_day, rate=6.5):
    energy = round(units * rate, 2)
    fee = 0
    if paid_day > SETTINGS["due_day"]:
        days_late = int(paid_day) - int(SETTINGS["due_day"])
        fee = FIXED_FEE + days_late * int(SETTINGS["fee_per_day"])
    return energy + fee


for line in sys.stdin.read().split():
    units, paid_day = line.split(":")
    total = bill_amount(float(units), paid_day)
    print(f"paid on day {paid_day}: Rs {total}")
