import unittest

from src.totals import order_total


class OrderTotalTest(unittest.TestCase):
    def test_sums_price_times_qty(self):
        items = [{"price": 1.25, "qty": 2}, {"price": 0.5, "qty": 3}]
        self.assertEqual(order_total(items), 4.0)
