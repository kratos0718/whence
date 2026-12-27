hourly_rate = 20
grace_minutes = 10


def rate_for_day(day):
    global hourly_rate
    if day in ("Sat", "Sun"):
        hourly_rate = 35
    return hourly_rate


def charge(minutes, day):
    rate = rate_for_day(day)
    billable = max(0, minutes - grace_minutes)
    hours = -(-billable // 60)
    return hours * rate


def car_report(plate, minutes, day):
    fee = charge(minutes, day)
    return f"{plate}: {minutes} min on {day}, fee Rs {fee}"


print(car_report("KA-01", 130, "Sat"))
print(car_report("MH-12", 45, "Mon"))
print(car_report("TN-07", 200, "Mon"))
