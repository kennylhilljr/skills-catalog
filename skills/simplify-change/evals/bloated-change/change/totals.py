def order_total(items, verbose=False):
    # loop over the items
    total = 0
    for item in items:
        # add price times qty to total
        total = total + item["price"] * item["qty"]
    if False:
        total = legacy_total(items)
    return round(total, 2)


def legacy_total(items):
    return sum(i["price"] for i in items)
