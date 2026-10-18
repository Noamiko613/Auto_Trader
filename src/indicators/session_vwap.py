import datetime
import backtrader as bt


class SessionVWAP(bt.Indicator):
    """
    Session-anchored VWAP (Volume-Weighted Average Price).
    Resets at regular market open (default 09:30 ET).
    """
    lines = ('vwap',)
    params = (
        ('session_start', datetime.time(9, 30)),
    )
    plotinfo = dict(subplot=False)
    plotlines = dict(vwap=dict(color='orange', linewidth=1.5))

    def __init__(self):
        self.cum_vol = 0.0
        self.cum_pv = 0.0
        self.current_date = None

    def next(self):
        dt = self.data.datetime.datetime(0)
        date = dt.date()
        time = dt.time()

        # Reset cumulative values on new day or session open crossing
        if self.current_date != date:
            self.current_date = date
            self.cum_vol = 0.0
            self.cum_pv = 0.0

        if time >= self.p.session_start:
            typical_price = (self.data.high[0] + self.data.low[0] + self.data.close[0]) / 3.0
            vol = max(float(self.data.volume[0]), 0.0)
            if vol > 0:
                self.cum_pv += typical_price * vol
                self.cum_vol += vol
                self.lines.vwap[0] = self.cum_pv / self.cum_vol
            else:
                if len(self) > 1 and self.cum_vol > 0:
                    self.lines.vwap[0] = self.lines.vwap[-1]
                else:
                    self.lines.vwap[0] = typical_price
        else:
            # During premarket before 09:30, fall back to current close price
            self.lines.vwap[0] = self.data.close[0]
