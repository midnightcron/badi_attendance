# Lane occupancy plans (Belegungspläne)

Published by the Sportamt Stadt Zürich on the pool pages:
- https://www.stadt-zuerich.ch/de/stadtleben/sport-und-erholung/sport-und-badeanlagen/hallenbaeder/oerlikon.html
- https://www.stadt-zuerich.ch/de/stadtleben/sport-und-erholung/sport-und-badeanlagen/hallenbaeder/city.html

Each subfolder is a download date. Keep old versions: the plans change by season
(e.g. "ab 09. Oktober 2026") and around holidays, which matters for predictions.

## What the lane plans contain
- One row per 30 min (06:00 to 24:00), one cell per lane per weekday. Oerlikon
  Schwimmerbecken has 8 lanes, City Schwimmerbecken 6, City Variobecken 4.
- Code 1 = Öffentlichkeit (public). Other codes are clubs, schools and courses (the
  legend is in the PDF). Grey-marked cells alternate every two weeks.
- Only long-term bookings ("Dauerbelegungen"). Short-term bookings are not shown,
  but at least 4 lanes are always public during opening hours.
- Holiday weeks get their own plans (here 21.-27.12. and 28.12.-3.1. for Oerlikon),
  plus separate opening hours (oeffnungszeiten-*-weihnachten-2026.pdf).

## Parsing note
The PDFs have a text layer, but cells without a code collapse in plain text
extraction (rows then show 55 instead of 56 codes). Parse with token x positions
mapped to the day/lane column grid, not by splitting text.
