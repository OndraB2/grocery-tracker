# Grocery tracker

Skript, který vezme PDF dodací list z [Rohlík.cz](https://www.rohlik.cz), pomocí OpenAI roztřídí položky do kategorií a zapíše je do Google Sheets. Z tabulky pak jde snadno sledovat, kolik utrácím za ovoce, maso, drogerii atd.

## Jak to funguje

1. Z PDF se vytáhne text (`pypdf`).
2. Text se pošle do `gpt-4o-mini`, který vrátí seznam položek s cenou a kategorií.
3. Množství a jednotku (`ks` / `kg`) nepočítá AI, ale Python z řádku typu `2× 44,90 Kč` nebo `0.520 kg × 39,90 Kč/kg`. Je to spolehlivější.
4. Datum nákupu se bere z faktury („Doručit do: …“).
5. **Hlídač zdražování:** pro každou položku se spočítá jednotková cena (cena / množství) a porovná se s průměrem všech dřívějších nákupů stejné položky v tabulce.
6. Všechny položky se připíšou jako nové řádky do tabulky `Grocery_tracker`.

Do tabulky se zapisují sloupce **Datum, Název, Kategorie, Množství, Jednotka, Cena (Kč), Trend**.

Sloupec **Trend** je prázdný, pokud se cena změnila o méně než 10 % nebo pokud položka ještě nemá historii. Jinak obsahuje:
- `⚠️ ZDRAŽENO o 15 % (dříve: 39,90 Kč / kg)`
- `📉 ZLEVNĚNO o 12 %`

Položky se párují podle názvu a jednotky. Cenu za kus a cenu za kilo nelze porovnat, takže se nesrovnávají. Hranici 10 % jde změnit v konstantě `HRANICE_ZMENY`.

### Kategorie

Ovoce a zelenina · Pečivo · Mléčné a chlazené · Maso a ryby · Trvanlivé potraviny · Sladkosti a slané snacky · Nápoje (nealko) · Alkohol · Drogerie a domácnost · Ostatní / Zvířata

Kategorie jsou ve slovníku `KATEGORIE` v `kategorizator.py`. Když tam nějakou přidáš nebo přejmenuješ, prompt se upraví sám. Zahrnou se i poplatky jako papírové tašky nebo spropitné, pokud jsou nenulové.

## Instalace

Potřebuješ Python 3.10+.

```bash
git clone git@github.com:OndraB2/grocery-tracker.git
cd grocery-tracker
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### OpenAI klíč

```bash
cp .env.example .env
```

Do `.env` doplň svůj klíč z <https://platform.openai.com/api-keys>.

### Google Sheets

1. V [Google Cloud Console](https://console.cloud.google.com/) vytvoř projekt a zapni **Google Sheets API** a **Google Drive API**.
2. Vytvoř **service account** a stáhni si k němu klíč ve formátu JSON.
3. Ulož ho do složky projektu jako `credentials.json`. Jak má soubor vypadat, ukazuje `credentials.example.json`.
4. Vytvoř Google tabulku s názvem **`Grocery_tracker`** a nasdílej ji e-mailu service accountu (`client_email` v `credentials.json`) s právem **Editor**.

Když je první list prázdný, skript do něj sám zapíše hlavičku.

## Použití

Stáhni si z Rohlíku dodací list, ulož ho jako `faktura.pdf` do složky projektu a spusť:

```bash
python kategorizator.py
```

Výsledek se vypíše do konzole a zapíše do tabulky.

> ⚠️ Každé spuštění připíše řádky znovu. Když stejnou fakturu zpracuješ dvakrát, budou v tabulce dvakrát.

## Soubory

| Soubor | K čemu je |
|---|---|
| `kategorizator.py` | celý skript |
| `requirements.txt` | Python závislosti |
| `.env.example` | šablona pro `.env` s OpenAI klíčem |
| `credentials.example.json` | šablona pro Google service account klíč |

`.env`, `credentials.json` a PDF faktury jsou v `.gitignore`. Obsahují klíče a osobní údaje, takže do gitu nepatří.
