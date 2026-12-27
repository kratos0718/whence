STOPS = ["Pune", "Lonavala", "Karjat", "Kalyan", "Thane", "CSMT"]
MINUTES_PER_STOP = 12


def route_for(train_no):
    stops = STOPS
    if train_no % 2:
        stops.pop(1)
    return stops


def journey_minutes(stops):
    return (len(stops) - 1) * MINUTES_PER_STOP


for train_no in (101, 102, 103):
    stops = route_for(train_no)
    print(train_no, journey_minutes(stops), ", ".join(stops))
