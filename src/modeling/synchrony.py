"""Check whether two thirds of active users move with the portfolio."""

MIN_USERS = 5


def vote(moves):
    net = sum(moves)
    up, down = sum(x > 0 for x in moves), sum(x < 0 for x in moves)
    active = up+down
    aligned = up if net > 0 else down if net < 0 else 0
    return {"up": up, "down": down, "net": str(net),
            "vote": active >= MIN_USERS and 3*aligned >= 2*active}
