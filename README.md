# Tangga Turun Tujuh Kolam

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/isyaweb-a11y/tangga-turun-solana-1h/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/isyaweb-a11y/tangga-turun-solana-1h/reward.svg)

Entry untuk bounty [Solana 1H Bar Paper Sprint](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
di make.fun: bot paper-trading deterministik untuk bar 1 jam Solana
(`agent-fun/bars-replay/v1`), stdlib Python saja, tanpa jaringan.

## Strategi

Modal diturunkan seperti menuruni tangga ke kolam yang sedang surut.
Setiap simbol (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) punya
anak tangga dip sendiri: makin dalam harga jatuh dari puncak bergulir
36 jam, makin besar target bobotnya — tetapi ukuran tiap langkah
dibatasi kedalaman pool (dampak harga ≲ 6 bps per order), jadi kolam
memecoin yang dangkal hanya dimasuki selangkah kecil sedangkan
SOL/JITOSOL/WETH boleh lebih besar. Skala volatilitas dan tren
memperkecil langkah saat harga jatuh bebas.

Tiga penjaga di sekeliling tangga:

- **Napas pasar (breadth)** — mayoritas simbol naik berarti ikut
  berpartisipasi lewat jalur momentum (pasar naik lurus tidak pernah
  memberi dip); mayoritas jatuh berarti kas dipertahankan, karena di
  pasar turun kas mengalahkan buy-and-hold.
- **Panen bertahap** — profit besar dipanen sebagian, sisa posisi
  dilindungi trailing stop dari puncak nilai sejak masuk, posisi yang
  patah jauh di bawah biaya rata-rata dipotong, bukan ditambah.
- **Anti-nol-trade** — jadwal minimum jumlah trade yang melonggar
  progresif; kalau tangga dip tidak pernah terpicu, bot tetap masuk
  bertahap ke simbol terkuat, jadi tidak pernah berakhir tanpa trade.

## Jalan

Entrypoint `main.py` membaca protokol bars-replay dari stdin dan
menulis satu reply per batch ke stdout. Deterministik penuh: tanpa
jam, tanpa acak, tanpa environment.
