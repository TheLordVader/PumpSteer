# PumpSteer

- **Utvecklingsprinciper.** Minimera uppvärmningskostnaden med bibehållen komfort och säker drift i olika installationer. Pröva befintliga lösningar först. Kräv en konkret förbättring av ekonomi, komfort, driftsäkerhet, användbarhet eller underhållbarhet för varje tillägg. Mät också löpande arbete och komplexitet. Ta bort dubbla beslut före nya lager.
- Behåll Base som enkel upstream-nära grund och utveckla avancerad ekonomi i HEPS. Adaptive Base och dess separata förvärmningsinlärning finns kvar för kompatibilitet. Bevara användarval, historik och återgång. Håll modellskattningar åtskilda från mätdata.
- Jämför samma tidsordnade underlag, beslut, begränsningar och avrundade mottagaranrop vid renodling. Dokumentera avsiktliga skillnader separat. Kräv noll oförklarade avvikelser och prova både direkt uppgradering och återgång.

- **Utgå från verklig drift.** Anpassa funktionerna till verkliga installationer och hur deras givare normalt rapporterar, även glest och med oförändrade värden. Återanvänd befintlig validering där den räcker. Motivera varje ytterligare tidsgräns, kvalificeringskrav eller spärr med det konkreta problem den löser och prova både normal drift och det avsedda felfallet. Välj enkel, robust och begriplig kod. Undvik dubbel validering och överkonstruktion. Bevara nödvändiga säkerhetsfunktioner och reservvägar.


- **Referens för Base.** Använd Johans officiella v2.3.0 (`1011e5de6ab737f8c0832af501b4ddf1b157635b`) för regressionstest med adaptiv styrning avstängd. Kör `tests/probes/base_output_parity.py` mot den referensen. Redovisa skillnader som följer av tillval och säkerhetsfunktioner.

## Betaversioner på ägarens fork

För verifierade betakandidater gäller ett stående GO för att uppdatera utvecklingsgrenen på ägarens fork, publicera nästa tagg som GitHub-prerelease och slutföra publiceringskontrollerna. Använd nästa lediga betaversion och kontrollera att manifest, inställningar, ändringslogg och tagg avser samma version.

- Kör berörda offlineprov, Python-sviten, panelproven, Ruff och versionskontrollen. Kontrollera GitHub-resultatet för exakt kandidatcommit, inklusive HACS Validation, Hassfest och matrisen i Lint, Format, Test. Starta matrisen på kandidatgrenen när den inte startar automatiskt. Efter publicering ska CI & Release ha verifierat taggen och bifogat `pumpsteer.zip` till rätt prerelease.
- Håll den publika granskningsguiden och länken från README aktuella med vad som ändrats, jämförelse mot föregående version, verifiering och begränsningar. Vid gränssnittsändringar ska bilderna komma från den aktuella kandidaten med syntetiska entiteter och värden.
- Integration till `main`, ändringar hos upstream, produktionsåtkomst, installation och fysisk verifiering kräver uttryckligt GO för den aktuella åtgärden.
