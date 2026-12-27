innings = {
    "Arjun": [(45, True), (3, False), (78, True), (12, True)],
    "Meera": [(102, True), (0, True), (7, True), (51, False)],
}


def display_runs(runs):
    return round(runs, -1)


def batting_average(scores):
    dismissals = [runs for runs, out in scores if out]
    shown = [display_runs(runs) for runs in dismissals]
    return sum(shown) / len(dismissals)


def not_out_count(scores):
    return sum(1 for _, out in scores if not out)


for player, scores in innings.items():
    runs = sum(r for r, _ in scores)
    average = batting_average(scores)
    print(f"{player}: {runs} runs, average {average:.2f}, not out {not_out_count(scores)}")
