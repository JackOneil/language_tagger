# TODO / Požadavky

## ✅ Hotovo

- [x] **Cache naskenovaných filmů / seriálů** — výsledky scanu se ukládají do `scan_cache.json`, přežijí restart aplikace a zobrazují se bez nutnosti opakovaného skenu. K dispozici je **Force Re-read** (kompletní resken) i **Re-read Changed** (pouze změněné složky dle mtime). *(hotovo ve v3.2.0)*
- [x] **Refactor GUI na vícero tabů** — dashboard je rozdělen na záložky: Settings, Subtitles, Webhooks, Check & Run, Logs. *(hotovo ve v3.2.0)*
- [x] **Chybějící EN překlady** — "TVDB API klíč" je nahrazen za TMDB API Key a má plný EN i CZ překlad v obou slovnících (`index.html`, `films.html`). *(hotovo ve v3.2.0)*
- [x] **Webhook integrace Radarr / Sonarr** — endpointy `/webhook/radarr` a `/webhook/sonarr` s autentizací přes `X-Api-Key`. *(hotovo ve v3.2.0)*
- [x] **Automatické stažení chybějícího plakátu** — pokud u filmu/seriálu chybí poster, stáhne se automaticky z TMDB před aplikováním vlajek (manuální běh, cron i webhook). Jazyk hledání se nastavuje v Settings (`poster_language`, výchozí `cs-CZ`). *(hotovo ve v3.3.0)*
- [x] **Praktičtější detail filmu v `/films`** — vedle plakátu jazyky, zdroj detekce a důvod přeskočení; editace `language.*` override, náhled vlajek a výběr plakátu z TMDB přímo v modalu. *(hotovo ve v3.4.0)*
- [x] **Historie běhů** — čas, režim (ruční/cron/webhook/titulky), stav a počty OK/přeskočeno/chyb; filtr podle režimu, stavu a data; export CSV/JSON. *(hotovo ve v3.5.0)*
- [x] **Lightbox/zoom posteru** — kliknutí na plakát v detailu `/films` otevře fullscreen náhled ve skutečném rozlišení (včetně vlajek) s zoomem, posunem a přizpůsobením. *(hotovo ve v3.5.0)*

## 🔜 Nápady / budoucí práce

- Rozšířit sadu vlajek v `overlay/` (aktuálně: `ces, cze, eng, fre, ger, ita, jpn, kor`).
- [x] **Sanitizace pro git** — `.gitignore` (config.yaml, runtime cache, pycache, .venv), secret-free `config.example.yaml`, návod na inicializaci/aktualizaci běžící verze v `README.md` a `AGENTS.md`. *(připraveno 2026-12-23)*
- [x] Inicializovat git repozitář a pushnout do `git@github.com:JackOneil/language_tagger.git`. *(2026-12-23)*
