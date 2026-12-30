# What's new

Customers see these notes: in the bot after they update, and on the website's Trading Bot page.
Write a few short, plain bullets under a `## <version>` heading for every release. The build fails
when the version it builds has no notes here.

## 1.2.1
- Gold trades are now held: they keep their stop loss, have no take profit, and close at 20:40 UTC (4:40 am Malaysia time). Expect more losing trades than before; winning trades are given room to run.
- Gold trades also stay open through news. Other pairs work as before.
- Keep MetaTrader 5 and the bot running until gold closes. If your PC is off, the trade stays open on its stop loss and closes when you start the bot again.

## 1.2.0
- Stocks (Apple, Microsoft, NVIDIA, Google, Amazon, Meta, Tesla) now show their logo and name in the pairs list.
- After each update, the bot shows what's changed, once.

## 1.1.9
- Skips signals the server holds back (e.g. gold outside 07:00–20:00 UTC) instead of trading them.

## 1.1.8
- Set your own adaptive stop-loss and take-profit in Settings.

## 1.1.7
- Set a different lot size for each pair.

## 1.1.6
- Set your own daily profit target and daily loss limit, or no limit.

## 1.1.5
- Fixed "no longer linked" showing after re-linking. Unlinking on the website or in the bot now updates both.

## 1.1.4
- The activity log can be resized, and has a Clear button.

## 1.1.3
- New "Run test trade" button: checks signals arrive, then opens and closes one small test trade.

## 1.1.2
- Trades gold Monday to Saturday and checks for signals every 2 seconds.
- Clearer status during signal outages, and no false "no longer linked" messages.

## 1.1.1
- New two-column layout: activity log on the right, and a Settings page with Unlink.
- Copy button for the link code.

## 1.1.0
- Pair logos in the pairs list.
