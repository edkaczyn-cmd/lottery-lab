# Lottery Forecast Lab

The lab page (in `lab/`) is published with GitHub Pages and refreshed every night by
`.github/workflows/refresh-lab.yml`:

- `update_lab.py` adds any new Lucky Day Lotto and Powerball draws to `lab/data/*.txt`
  (it only appends draws newer than the last one on file, after checking each one)
  and writes current jackpots to `lab/data/live.json`.
- The changes are committed, and the page is redeployed.

To refresh right away: **Actions → Refresh lottery lab → Run workflow**.

- `update_scratch.py` refreshes scratch-off prize counts into `lab/data/scratch.json`.

Sources: Lottery USA (Lucky Day draws, jackpots), New York State open data (Powerball
draws), Powerball.com and the Illinois Lottery when they can be reached, and Lottery
Valley's Illinois scratch-off pages (which republish the Illinois Lottery's prize
reports). Games Lottery Valley doesn't list keep their last figures, marked with their date.
