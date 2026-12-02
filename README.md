# Wyszukiwanie zaszyfrowanych danych w relacyjnej bazie


## Uruchomienie krok po kroku

1. Utwórz środowisko Python i zainstaluj projekt:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
   ```

2. Uruchom bazę danych:

   ```powershell
   docker compose up -d --wait --wait-timeout 120
   ```

3. Sprawdź połączenie:

   ```powershell
   .\.venv\Scripts\python.exe -m cse_benchmark check-db
   ```

   Jeśli wszystko działa, zobaczysz: `PostgreSQL connection OK (SELECT 1 = 1).`

4. Uruchom testy:

   ```powershell
   .\.venv\Scripts\python.exe -m pytest
   ```

   Test połączenia z prawdziwą bazą jest domyślnie pomijany. Aby go uruchomić, wpisz:

   ```powershell
   $env:CSE_TEST_DB = "1"
   .\.venv\Scripts\python.exe -m pytest
   Remove-Item Env:CSE_TEST_DB
   ```

## Dane do połączenia


| Ustawienie | Wartość | Zmienna środowiskowa |
| --- | --- | --- |
| Adres | `127.0.0.1` | `PGHOST` |
| Port | `5432` | `PGPORT` |
| Nazwa bazy | `cse_benchmark` | `PGDATABASE` |
| Użytkownik | `cse` | `PGUSER` |
| Hasło | `cse_local` | `PGPASSWORD` |


## Klucze lokalne

Utwórz klucze jednorazowo:

```powershell
python -c "from cse_benchmark.keys import create_keys_file; create_keys_file()"
```

Plik `secrets/keys.json` zawiera osobne klucze szyfrowania
i indeksowania. Jest pomijany przez Git.

Aplikacja odczytuje klucze przez `load_keys()`.
Brak lub niepoprawna zawartość pliku powoduje błąd.
Istniejący plik nie jest automatycznie nadpisywany.

Do odczytu wcześniejszych szyfrogramów potrzebny jest pierwotny
klucz szyfrowania. Nie usuwaj ani nie zastępuj pliku kluczy,
jeśli chcesz zachować możliwość odczytu danych.

Testy kluczy, w tym odczytu po ponownym uruchomieniu Pythona:

```powershell
python -m pytest tests/test_keys.py -v
```


## Scenariusze danych benchmarku

Generowanie:

    python -m cse_benchmark generate-datasets

Zbiory: 1 000, 10 000 i 100 000 rekordów.
Dla każdego rozmiaru generowane są rozkłady uniform i skewed.
Domyślny seed: 42. Wersja scenariuszy: 1.

Generator rezerwuje jeden rekord dla UnikatowyTestowy i trzy
rekordy dla RzadkiTestowy.

W rozkładzie uniform pozostałe rekordy są dzielone możliwie
równomiernie między dziesięć bazowych nazwisk.

W rozkładzie skewed nazwisko Nowak otrzymuje połowę pozostałych
rekordów, z zaokrągleniem w dół. Reszta jest dzielona możliwie
równomiernie między pozostałe dziewięć nazwisk.

Wspólne zapytania:
- zero: NieobecnyTestowy;
- one: UnikatowyTestowy;
- few: RzadkiTestowy;
- many: Nowak, z dodatkowymi spacjami i wielkimi literami.

Każdy zbiór zawiera oczekiwane identyfikatory wyników.
Manifest zawiera konfiguracje, liczebności wyników, wersję Pythona
oraz sumy SHA-256 wygenerowanych plików.

Strategie A, B i C należy porównywać na tych samych kontaktach
i zapytaniach w obrębie scenariusza.

Generowanie danych i sprawdzanie poprawności należy wykonywać
poza pomiarem czasu wyszukiwania.


## Benchmark wyszukiwania

Najpierw wygeneruj scenariusze, a następnie uruchom benchmark:

```powershell
python -m cse_benchmark generate-datasets
python -m cse_benchmark benchmark-search
```

Domyślnie wykonywane są 3 rozgrzewki i 30 zapisywanych
powtórzeń dla każdej strategii i każdego zapytania.
Pomiar obejmuje całe wywołanie funkcji wyszukiwania:
normalizację, komunikację z bazą, pobranie danych,
odszyfrowanie oraz weryfikację kandydatów wykonywaną
wewnątrz strategii.

Przygotowanie danych, kontrola oczekiwanych identyfikatorów
i zapis CSV odbywają się poza mierzonym czasem.

Benchmark korzysta z osobnego, tymczasowego schematu PostgreSQL.
Podczas działania zapisuje plik `.partial.csv`. Po poprawnym
zakończeniu zmienia go na docelowy plik CSV. Towarzyszący plik
`.metadata.json` zawiera parametry serii, liczbę zapisanych
wierszy i pole `completed`.

## Metryki bazy danych

Po wygenerowaniu scenariuszy uruchom osobny pomiar ładowania, rozmiarów
i planów zapytań:

```powershell
python -m cse_benchmark database-metrics
```

Na początek można wybrać jeden scenariusz i własną ścieżkę wyniku:

```powershell
python -m cse_benchmark database-metrics --scenario uniform_1000_seed42 --output results/raw/database_metrics_1k.json
```

Polecenie weryfikuje sumy SHA-256 zbiorów z manifestu, tworzy dla
każdego scenariusza osobny tymczasowy schemat PostgreSQL i usuwa go po
pomiarze. Wynik zapisuje jako JSON. Istniejący plik wynikowy nie jest
nadpisywany; dla kolejnego uruchomienia podaj inną ścieżkę `--output`.

W polu `loading_ns` jest czas pierwszego załadowania każdej strategii:
przygotowanie wartości po stronie klienta (w tym szyfrowanie i tokeny),
przesłanie danych oraz zapis w bazie. Tworzenie tabel i indeksów oraz
`ANALYZE` odbywają się poza tym pomiarem. Strategie ładowane są w
kolejności A, B, C. Czasy są w nanosekundach.

W polu `storage` rozmiary są w bajtach: `table_bytes` obejmuje tabelę
i jej dane TOAST, `indexes_bytes` wszystkie indeksy tabeli (także klucz
główny), a `total_bytes` sumę podawaną przez PostgreSQL.
`search_index_bytes` podaje osobno rozmiar indeksu nazwiska lub tokenu
dla strategii A i C. Strategia B nie ma takiego indeksu.

W polu `query_plans` są wyniki `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`.
Strategie A i C mają osobny plan dla każdego wspólnego zapytania.
Strategia B ma jeden plan `all_rows`, ponieważ SQL pobiera wszystkie
wiersze, a porównanie nazwisk zachodzi dopiero w Pythonie. `EXPLAIN
ANALYZE` rzeczywiście wykonuje SQL, ale jego czasy dotyczą pracy
PostgreSQL; nie obejmują odszyfrowywania, transferu i budowania wyniku
po stronie klienta. Pełny czas wyszukiwania pozostaje w benchmarku CSV.

## Raport i wykresy z benchmarku

W aktywnym środowisku `.venv` zainstaluj obsługę wykresów i wskaż zapisany
plik CSV. PostgreSQL nie jest potrzebny podczas generowania raportu.

```powershell
python -m pip install -e ".[reports]"
python -m cse_benchmark benchmark-report --input results/raw/search_benchmark_v1.csv
```

Obok CSV powinien znajdować się plik `*.metadata.json` z zakończonego
benchmarku. Polecenie obsługuje również starszą parę `measurements.csv`
i `metadata.json`. Każdy raport dotyczy jednej serii pomiarowej.
Wyniki znajdziesz w `results/reports/<run_id>/`. Opcja `--output` pozwala
wskazać inny, nowy katalog, np. przy ponownym generowaniu raportu.

| Plik | Zawartość |
| --- | --- |
| `summary.csv` | Liczba powtórzeń, mediana, Q1, Q3, IQR (Q3 − Q1), minimum i maksimum w ms dla każdej kombinacji scenariusza, zapytania i strategii. |
| `time_vs_records.svg` | Czas względem wielkości tabeli. Każdy panel pokazuje jeden rozkład, seed i kategorię zapytania. W kategorii „wiele” liczba zwróconych rekordów może rosnąć wraz z tabelą. |
| `time_vs_results.svg` | Czas względem rzeczywistej liczby odpowiedzi. Wielkość tabeli jest stała w obrębie panelu. Oś X używa skali symetrycznej logarytmicznej, która uwzględnia zero. |

Punkty oznaczają mediany, a pionowe odcinki pokazują zakres od Q1 do Q3.
Kwartyle są interpolowane między pomiarami metodą `inclusive` z modułu
`statistics`. Dla jednego powtórzenia Q1 i Q3 są równe jedynej obserwacji.
Wykres zależności od wielkości tabeli najlepiej czytać na serii obejmującej
kilka rozmiarów.
