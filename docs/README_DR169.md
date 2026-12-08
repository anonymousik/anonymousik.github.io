# Darkness Rises v1.69.0 — Instrukcja i Dokumentacja Narzędzia

Narzędzie `dr_v169_server_bootstrap.py` łączy w jednym miejscu:
- **Lokalny serwer prywatny (`Go`)** dla protokołu/sesji/świata/walki/progresji/persystencji *Darkness Rises* (`v1.69.0`),
- **Aktywny Mostek TCP (`Active Bridge`)** przekierowujący ruch między klientem a lokalnym lub docelowym serwerem z podglądem ruchu i statystykami,
- **Narzędzie lokalnego patchera APK (`tools/apk_patcher_tool.py`)** ułatwiające inspekcję, podmianę wpisów konfiguracyjnych i przygotowanie lokalnej paczki klienta,
- **Panel WWW (`http://127.0.0.1:8080`)** do kontroli procesów, aktualizacji (`updates/*.json`), kopii zapasowych (`backups/`) i rollbacku.

---

## 1. Tryb 1: Samodzielny serwer lokalny (`Local Private Server`)

1. Uruchom skrypt panelu:
   ```bash
   python3 dr_v169_server_bootstrap.py --project-dir ./dr_v169_server --tcp-addr 0.0.0.0:9000 --panel-port 8080
   ```
```python:Termux Bootstrap & Default Hosts Context Manager:dr_v169_server_bootstrap.py
3. Serwer kompiluje binarkę `./bin/dr_server` (`go build ./cmd/server`), nasłuchuje na porcie TCP `9000` oraz zapisuje stan kont, postaci i ekwipunku w `./data/dr_v169_state.json`.
4. Domyślne konta startowe: `admin` / `admin123` oraz `player1` / `pass123` (z włączoną opcją automatycznej rejestracji nowych kont w `AuthCharacterConfig`).

---

## 2. Tryb 2: Aktywny Mostek oryginalnych/zewnętrznych serwerów na lokalny (`Active Bridge`)

Aktywny mostek pozwala przechwytywać połączenia TCP na wskazanym adresie lokalnym (np. `127.0.0.1:9010` lub lokalnie przekierowanym porcie docelowym) i kierować je do:
- **lokalnego serwera prywatnego** (np. `127.0.0.1:9000`), albo
- **wskazanego zdalnego/zewnętrznego endpointu** (np. `host:port`), przy jednoczesnym liczeniu bajtów i logowaniu ramek w panelu WWW.

### Jak używać z oryginalnym klientem gry:
1. W zakładce **Aktywny Mostek TCP** wpisz:
   - `Listen Addr` (np. `127.0.0.1:9010`),
   - `Target Addr` (np. `127.0.0.1:9000` dla lokalnego serwera lub docelowy `host:port`).
2. Kliknij **Uruchom mostek**.
3. Skieruj klienta gry (poprzez konfigurację lokalną, przekierowanie portów/DNS w sieci lokalnej lub spatchowany APK) na adres nasłuchu mostka.
4. Obserwuj na żywo aktywne połączenia, przesłane bajty oraz logi ramek w panelu WWW.

---

## 3. Tryb 3: Lokalny Patcher APK (`tools/apk_patcher_tool.py`)

Skrypt automatycznie generuje narzędzie `tools/apk_patcher_tool.py`, które pozwala przygotować lokalną paczkę klienta `.apk` do pracy z lokalnym serwerem lub mostkiem:

1. **Inspekcja archiwum APK:**
   ```bash
   python3 ./dr_v169_server/tools/apk_patcher_tool.py inspect sciezka/do/oryginalnego.apk
   ```
2. **Modyfikacja i wygenerowanie spatchowanego APK:**
   ```bash
   python3 ./dr_v169_server/tools/apk_patcher_tool.py patch sciezka/do/oryginalnego.apk \
     --out ./dr_v169_server/dist/dr_v169_local.apk \
     --host 127.0.0.1 --port 9000 \
     --replace "stary.host.gry:9000=127.0.0.1:9000"
   ```
   *(Narzędzie automatycznie tworzy kopię zapasową `.bak` oryginalnego pliku i osadza `assets/dr_local_override.json`.)*
3. **Wyrównanie i podpisanie APK przed instalacją na Androidzie:**
   - Wyrównanie (`zipalign -p -f 4 ...`) oraz podpisanie (`apksigner sign ...`) są wymagane przez system Android po jakiejkolwiek modyfikacji zawartości archiwum APK.

---

## 4. Zarządzanie kolejnymi aktualizacjami (`Updates & Rollback`)

- Paczki aktualizacji znajdują się w katalogu `updates/update_*.json` lub można je tworzyć bezpośrednio w panelu WWW.
- Kliknięcie **Zastosuj** tworzy automatyczny snapshot plików w katalogu `backups/<wersja>_<znacznik_czasu>/`, zapisuje nowe pliki i aktualizuje `updates/manifest.json`.
- Kliknięcie **Rollback** przywraca pliki z ostatniego snapshotu danej wersji i cofa wpis w `manifest.json`.