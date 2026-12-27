MENU = {"coffee": 30, "tea": 20, "samosa": 15, "sandwich": 60}
GST_RATE = 0.05


def add_order(item, quantity, order=[]):
    for _ in range(quantity):
        order.append(MENU[item])
    return order


def bill_total(prices):
    subtotal = sum(prices)
    tax = round(subtotal * GST_RATE, 2)
    return subtotal + tax


orders = [
    ("Asha", [("tea", 2), ("samosa", 1)]),
    ("Ravi", [("coffee", 1)]),
    ("Meena", [("sandwich", 1), ("coffee", 2)]),
]

for customer, items in orders:
    for item, qty in items:
        prices = add_order(item, qty)
    print(customer, bill_total(prices))
