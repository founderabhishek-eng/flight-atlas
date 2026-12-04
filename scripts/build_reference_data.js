// Rebuilds the reference data in flight_atlas/static/data.
//
//   git clone --depth 1 https://github.com/vradarserver/standing-data /tmp/standing-data
//   npm install all-the-cities world-atlas@2 i18n-iso-countries
//   node scripts/build_reference_data.js /tmp/standing-data
//
// Sources: VRS standing data (CC0), GeoNames via all-the-cities (CC BY 4.0),
// Natural Earth via world-atlas (public domain).
const fs = require('fs'), path = require('path');
const SD = process.argv[2] || 'standing-data';
const OUT = path.join(__dirname, '..', 'flight_atlas', 'static', 'data');
const iso = require('i18n-iso-countries');
iso.registerLocale(require('i18n-iso-countries/langs/en.json'));

function readCsv(file) {
  const txt = fs.readFileSync(file, 'utf8').replace(/^﻿/, '');
  const lines = txt.split(/\r?\n/).filter(Boolean);
  const head = parseLine(lines[0]);
  return lines.slice(1).map(l => { const v = parseLine(l); const o = {}; head.forEach((h, i) => o[h] = v[i] ?? ''); return o; });
}
function parseLine(l) {
  const out = []; let cur = '', q = false;
  for (let i = 0; i < l.length; i++) {
    const ch = l[i];
    if (q) { if (ch === '"') { if (l[i + 1] === '"') { cur += '"'; i++; } else q = false; } else cur += ch; }
    else if (ch === '"') q = true; else if (ch === ',') { out.push(cur); cur = ''; } else cur += ch;
  }
  out.push(cur); return out;
}
const walk = d => fs.readdirSync(d, { withFileTypes: true }).flatMap(e => e.isDirectory() ? walk(path.join(d, e.name)) : e.name.endsWith('.csv') ? [path.join(d, e.name)] : []);

// ---- airports
const airports = walk(path.join(SD, 'airports/schema-01')).flatMap(readCsv);
const apByIcao = new Map();
for (const a of airports) { const icao = a.ICAO || a.Code; if (icao && a.Latitude) apByIcao.set(icao, a); }

// ---- airlines: ICAO -> IATA
const airlines = readCsv(path.join(SD, 'airlines/schema-01/airlines.csv'));
const alIcaoToIata = new Map(), alNames = {};
for (const a of airlines) {
  if (a.ICAO && a.IATA && /^[A-Z0-9]{2}$/.test(a.IATA)) { if (!alIcaoToIata.has(a.ICAO)) alIcaoToIata.set(a.ICAO, a.IATA); }
  if (a.IATA && /^[A-Z0-9]{2}$/.test(a.IATA) && !alNames[a.IATA]) alNames[a.IATA] = a.Name;
  if (a.ICAO && !alNames[a.ICAO]) alNames[a.ICAO] = a.Name;
}

// ---- routes, keyed by flight designator (IATA if known, else ICAO)
const routes = walk(path.join(SD, 'routes/schema-01')).flatMap(readCsv);
const used = new Set();
const byAirline = {};
let kept = 0;
for (const r of routes) {
  if (!/^\d{1,4}$/.test(r.Number)) continue;
  const codes = r.AirportCodes.split('-');
  if (codes.length < 2 || !codes.every(c => apByIcao.has(c))) continue;
  const num = String(parseInt(r.Number, 10));
  const keys = [r.AirlineCode];
  const iata = alIcaoToIata.get(r.AirlineCode); if (iata) keys.push(iata);
  for (const k of keys) { (byAirline[k] ||= {})[num] = codes; }
  codes.forEach(c => used.add(c)); kept++;
}

// airport list: every airport with IATA code, plus those used by routes
const apList = [];
const apIndex = new Map();
for (const [icao, a] of apByIcao) {
  if (!(a.IATA || used.has(icao))) continue;
  apIndex.set(icao, apList.length);
  apList.push([icao, a.IATA || '', a.Name, a.Location || '', a.CountryISO2, +(+a.Latitude).toFixed(4), +(+a.Longitude).toFixed(4)]);
}
fs.writeFileSync(path.join(OUT, 'airports.json'), '[\n' + apList.map(x => JSON.stringify(x)).join(',\n') + '\n]');

// routes file: {airlineCode: "num:i-j;num:i-j..."} using airport indices
const routeOut = {};
for (const [al, nums] of Object.entries(byAirline)) {
  routeOut[al] = Object.entries(nums).map(([n, cs]) => n + ':' + cs.map(c => apIndex.get(c).toString(36)).join('-')).join(';');
}
fs.writeFileSync(path.join(OUT, 'routes.json'), JSON.stringify(routeOut));
fs.writeFileSync(path.join(OUT, 'airlines.json'), JSON.stringify(alNames));

// ---- cities >= 15k
const cities = require('all-the-cities').filter(c => c.population >= 15000)
  .map(c => [c.name, c.country, +c.loc.coordinates[1].toFixed(4), +c.loc.coordinates[0].toFixed(4), c.population]);
fs.writeFileSync(path.join(OUT, 'cities.json'), '[\n' + cities.map(x => JSON.stringify(x)).join(',\n') + '\n]');

// ---- countries (50m) with alpha-2 codes
const topo = require('world-atlas/countries-50m.json');
const manual = { 'Kosovo': 'XK', 'N. Cyprus': 'CY', 'Somaliland': 'SO', 'Siachen Glacier': 'IN', 'Indian Ocean Ter.': 'AU', 'Ashmore and Cartier Is.': 'AU' };
const missing = [];
for (const g of topo.objects.countries.geometries) {
  const name = g.properties.name;
  let a2 = g.id ? iso.numericToAlpha2(g.id) : null;
  if (!a2) a2 = manual[name] || null;
  if (!a2) missing.push(name + ':' + g.id);
  g.properties = { n: name, c: a2 || 'ZZ' };
}
fs.writeFileSync(path.join(OUT, 'countries.json'), JSON.stringify(topo));
const names = {}; for (const [k, v] of Object.entries(iso.getNames('en', { select: 'official' }))) names[k] = v; names.XK = 'Kosovo';
fs.writeFileSync(path.join(OUT, 'country-names.json'), JSON.stringify(names));
console.log({ routes: routes.length, kept, airlines: Object.keys(routeOut).length, airports: apList.length, cities: cities.length, missing });

// ---- shard routes by first char; airlines as {code:[name, icao]}
const shards = {};
for (const [al, s] of Object.entries(routeOut)) (shards[al[0]] ||= {})[al] = s;
for (const [ch, obj] of Object.entries(shards)) fs.writeFileSync(path.join(OUT, 'routes-' + ch + '.json'), JSON.stringify(obj));
fs.unlinkSync(path.join(OUT, 'routes.json'));
const alOut = {};
for (const a of airlines) {
  const iata = /^[A-Z0-9]{2}$/.test(a.IATA) ? a.IATA : '';
  if (iata && !alOut[iata] && a.ICAO) alOut[iata] = [a.Name, a.ICAO];
  if (a.ICAO && !alOut[a.ICAO]) alOut[a.ICAO] = [a.Name, a.ICAO];
  if (iata && !alOut[iata]) alOut[iata] = [a.Name, ''];
}
fs.writeFileSync(path.join(OUT, 'airlines.json'), JSON.stringify(alOut));
