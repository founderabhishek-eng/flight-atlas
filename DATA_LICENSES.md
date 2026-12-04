# Data sources and licences

The code is MIT-licensed. The data it ships with or downloads is not, and keeps its own terms:

| Data | Source | Licence | Where |
|---|---|---|---|
| Recorded flight tracks | [adsb.lol historical data](https://www.adsb.lol/docs/open-data/historical/) | ODbL 1.0 — attribute adsb.lol; share-alike applies to derived databases you publish | downloaded at run time |
| Recorded flight tracks | [OpenSky Network](https://opensky-network.org/) | OpenSky terms of use (non-commercial / research) | downloaded at run time, optional |
| Airports, airlines, flight-number routes | [VRS standing data](https://github.com/vradarserver/standing-data) | CC0 1.0 | `flight_atlas/static/data/airports.json`, `airlines.json`, `routes-*.json` |
| Towns over 15,000 people | [GeoNames](https://www.geonames.org/) via [all-the-cities](https://github.com/zeke/all-the-cities) | CC BY 4.0 | `flight_atlas/static/data/cities.json` |
| Country borders | [Natural Earth](https://www.naturalearthdata.com/) 1:50m via [world-atlas](https://github.com/topojson/world-atlas) | Public domain | `flight_atlas/static/data/countries.json` |
| Country names | [i18n-iso-countries](https://github.com/michaelwittig/node-i18n-iso-countries) | MIT | `flight_atlas/static/data/country-names.json` |
| d3, topojson-client | [d3](https://d3js.org) | ISC | `flight_atlas/static/vendor/` |

If you publish a database of tracks built with this app, the ODbL share-alike terms of adsb.lol data apply to it.
