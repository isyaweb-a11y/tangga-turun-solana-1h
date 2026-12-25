"""Tangga Turun Tujuh Kolam — paper bot untuk bar 1 jam Solana.

Idenya sederhana dan sengaja tidak meniru bot momentum/crossover biasa:
modal diturunkan seperti menuruni tangga ke kolam yang sedang surut.
Setiap simbol punya anak tangga sendiri; makin dalam harga jatuh dari
puncak bergulirnya, makin besar porsi yang berani ditambah, tetapi ukuran
tiap langkah dibatasi kedalaman pool supaya dampak harga tidak memakan
keuntungan sebelum mulai. Kolam memecoin yang dangkal hanya boleh
dimasuki selangkah kecil, SOL/JITOSOL/WETH yang dalam boleh lebih besar.

Tiga penjaga di sekeliling tangga itu:
1. Napas pasar (breadth): kalau mayoritas simbol sedang naik, bot ikut
   berpartisipasi lewat jalur momentum supaya tidak ketinggalan tren
   naik yang tidak pernah memberi dip; kalau mayoritas jatuh, kas
   dipertahankan — di pasar turun, kas adalah posisi yang mengalahkan
   buy-and-hold.
2. Panen bertahap: keuntungan di atas ambang dipanen sebagian, sisa
   posisi dilindungi trailing stop dari puncak nilai sejak masuk, dan
   posisi yang patah jauh di bawah biaya rata-rata dipotong separuh
   lalu habis, bukan ditambah membabi buta.
3. Anti-nol-trade: jadwal minimum jumlah trade yang melonggar progresif.
   Kalau tangga dip tidak pernah terpicu (pasar naik lurus atau datar),
   bot tetap masuk bertahap ke simbol terkuat, jadi tidak pernah
   mengakhiri jendela dengan nol atau terlalu sedikit trade.

Deterministik penuh: hanya membaca bar yang dikirim harness, tanpa jam,
tanpa acak, tanpa jaringan. Protokol agent-fun/bars-replay/v1 ditulis
sendiri di file ini (stdlib saja).
"""

import json
import math
import sys

# Anak tangga: (kedalaman dip dari puncak bergulir, target bobot ekuitas).
LADDER = (
    (0.012, 0.045),
    (0.024, 0.085),
    (0.040, 0.135),
    (0.060, 0.180),
    (0.090, 0.220),
)
DEEP = {"SOL": 1.0, "JITOSOL": 1.0, "WETH": 0.95}  # kolam dalam
SHALLOW_SCALE = 0.58                                # memecoin: langkah kecil
MAX_WEIGHT = 0.23
CASH_FLOOR = 0.10          # kas cadangan untuk anak tangga lebih dalam
SLIPPAGE_BPS = 300
# Jadwal anti-nol-trade: (bar tradeable ke-, minimum trade terkirim).
TRADE_SCHEDULE = ((6, 2), (14, 4), (26, 6), (40, 8), (56, 10))


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def hourly_vol(closes):
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i] > 0 and closes[i - 1] > 0][-24:]
    if len(rets) < 6:
        return 0.008
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


class Kolam:
    """Keadaan satu simbol: riwayat harga dan ingatan posisinya."""

    def __init__(self, symbol):
        self.symbol = symbol
        self.closes = []
        self.highs = []
        self.depth_usd = 0.0
        self.last_buy_bar = -99
        self.last_sell_bar = -99
        self.peak_value = 0.0     # nilai posisi tertinggi sejak masuk
        self.entered_bar = None

    def observe(self, bar):
        self.closes.append(float(bar["c"]))
        self.highs.append(float(bar["h"]))
        depth = bar.get("c_depth") or []
        if depth:
            self.depth_usd = int(depth[0]) / 1_000_000.0

    @property
    def close(self):
        return self.closes[-1] if self.closes else None

    def dip(self):
        """Seberapa dalam harga di bawah puncak bergulir 36 jam."""
        if not self.closes:
            return 0.0
        peak = max(self.highs[-36:])
        return max(0.0, 1.0 - self.closes[-1] / peak) if peak > 0 else 0.0

    def ret(self, bars):
        if len(self.closes) <= bars:
            return 0.0
        return self.closes[-1] / self.closes[-1 - bars] - 1.0

    def trend_up(self):
        fast = ema(self.closes[-24:], 8)
        slow = ema(self.closes[-48:], 24)
        return fast is not None and slow is not None and fast > slow


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: (s["price_scale"], s["qty_scale"])
                      for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.kolam = {s: Kolam(s) for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty, cost)
        self.sent = 0             # order terkirim (untuk jadwal anti-nol)
        self.counter = 0

    # --- pembukuan -------------------------------------------------
    def value_of(self, symbol, qty):
        kolam = self.kolam[symbol]
        if kolam.close is None or qty <= 0:
            return 0
        price_scale, qty_scale = self.scale[symbol]
        return int(qty * kolam.close * 10 ** self.quote_scale
                   // 10 ** (qty_scale + price_scale))

    def weight(self, symbol):
        qty, _ = self.positions.get(symbol, (0, 0))
        if self.equity <= 0:
            return 0.0
        return self.value_of(symbol, qty) / self.equity

    def exposure(self):
        return sum(self.weight(s) for s in self.symbols)

    def breadth(self):
        """Pecahan simbol yang sedang bernafas naik."""
        alive = [s for s in self.symbols if len(self.kolam[s].closes) >= 8]
        if not alive:
            return 0.5
        up = sum(1 for s in alive
                 if self.kolam[s].trend_up() or self.kolam[s].ret(12) > 0)
        return up / len(alive)

    def order(self, side, symbol, amount):
        self.counter += 1
        self.sent += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"tangga{self.counter}",
                "symbol": symbol, key: str(int(amount)),
                "max_slippage_bps": SLIPPAGE_BPS}

    # --- target bobot ----------------------------------------------
    def target_weight(self, symbol, breadth):
        kolam = self.kolam[symbol]
        dip = kolam.dip()
        target = 0.0
        for depth_needed, weight in LADDER:
            if dip >= depth_needed:
                target = weight
        # Jalur partisipasi: tren naik tanpa dip tetap dimasuki berarti,
        # karena hadiah hanya untuk yang mengalahkan buy-and-hold dan
        # pasar naik lurus tidak pernah memberi anak tangga dip.
        if breadth >= 0.55 and kolam.ret(12) > 0.012 and kolam.trend_up():
            target = max(target, 0.15)
        if target == 0.0:
            return 0.0
        # Napas pasar sesak: hanya dip yang benar-benar dalam yang
        # boleh dimasuki, sisanya kas menunggu.
        if breadth < 0.35 and dip < 0.04:
            return 0.0
        target *= DEEP.get(symbol, SHALLOW_SCALE)
        vol = hourly_vol(kolam.closes)
        target *= min(1.25, max(0.6, 0.0075 / vol))
        if not kolam.trend_up():
            target *= 0.5        # jatuh bebas: tangga jauh lebih hati-hati
        elif breadth >= 0.6:
            target *= 1.15
        return min(target, MAX_WEIGHT)

    def depth_cap_units(self, symbol):
        """Batas notional per order supaya dampak pool <= ~6 bps."""
        depth = self.kolam[symbol].depth_usd
        if depth <= 0:
            return int(400 * 10 ** self.quote_scale)
        cap_usd = max(150.0, depth * 0.00045)
        return int(cap_usd * 10 ** self.quote_scale)

    # --- keputusan per bar -----------------------------------------
    def decide(self, seq):
        bar_no = seq - self.warmup
        if bar_no < 0:
            return []
        orders = []
        breadth = self.breadth()

        # 1) Panen / potong dulu: jual tidak mendanai beli di reply sama,
        #    jadi penjualan diputuskan sebelum pembelian baru.
        for symbol in self.symbols:
            qty, cost = self.positions.get(symbol, (0, 0))
            if qty <= 0 or cost <= 0:
                continue
            kolam = self.kolam[symbol]
            value = self.value_of(symbol, qty)
            kolam.peak_value = max(kolam.peak_value, value)
            profit = value / cost - 1.0
            held = bar_no - (kolam.entered_bar or bar_no)
            sell_frac = 0.0
            if profit >= 0.06:
                sell_frac = 0.6
            elif profit >= 0.035 and kolam.dip() < 0.005:
                sell_frac = 0.5     # sudah pulih ke puncak: panen
            elif kolam.peak_value > cost * 1.03 and \
                    value < kolam.peak_value * 0.975:
                sell_frac = 1.0     # trailing stop dari puncak nilai
            elif profit <= -0.085:
                sell_frac = 1.0
            elif profit <= -0.055 and not kolam.trend_up():
                sell_frac = 0.5
            elif held >= 60 and profit >= 0.004:
                sell_frac = 0.5     # posisi tua yang hijau: kurangi
            if sell_frac > 0 and bar_no - kolam.last_sell_bar >= 4:
                sell_qty = int(qty * sell_frac)
                if sell_qty > 0:
                    orders.append(self.order("sell", symbol, sell_qty))
                    kolam.last_sell_bar = bar_no
                    if sell_frac >= 1.0:
                        kolam.peak_value = 0.0
                        kolam.entered_bar = None

        # 2) Turuni tangga: beli menuju target bobot, selangkah per bar.
        cash_left = self.cash
        floor_units = int(self.equity * CASH_FLOOR)
        candidates = []
        for symbol in self.symbols:
            kolam = self.kolam[symbol]
            if kolam.close is None or bar_no - kolam.last_buy_bar < 6:
                continue
            gap = self.target_weight(symbol, breadth) - self.weight(symbol)
            if gap > 0.04:
                candidates.append((gap, symbol))
        for gap, symbol in sorted(candidates, reverse=True):
            if cash_left <= floor_units:
                break
            want = int(gap * self.equity)
            spend = min(want, self.depth_cap_units(symbol),
                        cash_left - floor_units)
            if spend < 50 * 10 ** self.quote_scale:
                continue
            orders.append(self.order("buy", symbol, spend))
            cash_left -= spend
            kolam = self.kolam[symbol]
            kolam.last_buy_bar = bar_no
            if kolam.entered_bar is None:
                kolam.entered_bar = bar_no

        # 3) Anti-nol-trade: jadwal minimum yang melonggar progresif.
        required = 0
        for at_bar, minimum in TRADE_SCHEDULE:
            if bar_no >= at_bar:
                required = minimum
        if self.sent < required and cash_left > floor_units:
            ranked = sorted(
                (s for s in self.symbols if self.kolam[s].close is not None),
                key=lambda s: (self.kolam[s].ret(12), -self.kolam[s].dip()),
                reverse=True)
            for symbol in ranked:
                if self.sent >= required:
                    break
                if self.weight(symbol) >= MAX_WEIGHT - 0.02:
                    continue
                spend = min(int(0.045 * self.equity),
                            self.depth_cap_units(symbol),
                            cash_left - floor_units)
                if spend < 50 * 10 ** self.quote_scale:
                    continue
                orders.append(self.order("buy", symbol, spend))
                cash_left -= spend
                kolam = self.kolam[symbol]
                kolam.last_buy_bar = bar_no
                if kolam.entered_bar is None:
                    kolam.entered_bar = bar_no

        # 4) Partisipasi tren: target eksposur mengikuti napas pasar.
        #    Breadth lebar berarti pasar naik bersama — eksposur harus
        #    mendekati penuh supaya bisa mengalahkan buy-and-hold;
        #    breadth sempit berarti kas yang bekerja.
        market_ret24 = sum(self.kolam[s].ret(24) for s in self.symbols) \
            / max(1, len(self.symbols))
        if breadth >= 0.72 and market_ret24 > 0.012:
            exposure_target = 0.88
        elif breadth >= 0.72 and market_ret24 > 0.004:
            exposure_target = 0.68
        else:
            exposure_target = 0.0
        if bar_no >= 12 and exposure_target > 0 \
                and self.exposure() < exposure_target - 0.08 \
                and cash_left > floor_units and not orders:
            ranked = sorted(
                (s for s in self.symbols if self.kolam[s].close is not None
                 and bar_no - self.kolam[s].last_buy_bar >= 5
                 and self.weight(s) < MAX_WEIGHT - 0.03),
                key=lambda s: (self.kolam[s].ret(12)
                               + 0.5 * self.kolam[s].ret(36)), reverse=True)
            for symbol in ranked[:3]:
                spend = min(int(0.09 * self.equity),
                            self.depth_cap_units(symbol),
                            cash_left - floor_units)
                if spend >= 50 * 10 ** self.quote_scale:
                    orders.append(self.order("buy", symbol, spend))
                    cash_left -= spend
                    self.kolam[symbol].last_buy_bar = bar_no
                    if self.kolam[symbol].entered_bar is None:
                        self.kolam[symbol].entered_bar = bar_no
        return orders[:16]

    # --- protokol ----------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            if bar["symbol"] in self.kolam:
                self.kolam[bar["symbol"]].observe(bar)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]),
                                         int(p["cost_quote_units"]))
                          for p in account["positions"]}


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(msg)
            orders = bot.decide(int(msg["seq"]))
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
