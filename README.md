# Grocery tracker

Skript, který vezme PDF dodací list z [Rohlík.cz](https://www.rohlik.cz), pomocí lokálního AI modelu (Ollama) roztřídí položky do kategorií a zapíše je do Google Sheets. Z tabulky pak jde snadno sledovat, kolik utrácím za ovoce, maso, drogerii atd.

## Jak to funguje

1. Z PDF se vytáhne text (`pypdf`).
2. Položky, množství, jednotky (`ks` / `kg`) a ceny vytáhne Python přímo z textu. Rohlík má pravidelný formát: název, pak řádek typu `2× 44,90 Kč` nebo `0.520 kg × 39,90 Kč/kg` a pod ním cena. Součet položek se porovná s „Cena celkem“ na faktuře, a když nesedí, skript vypíše varování.
3. AI model dostane jen seznam nových názvů a ke každému vrátí kategorii. Může to být lokální model přes [Ollama](https://ollama.com) nebo OpenAI API, viz [Výběr AI modelu](#výběr-ai-modelu). Produkty, které už v tabulce jsou, převezmou kategorii z nejnovějšího řádku. Když ji tam ručně opravíš, platí oprava i pro další nákupy.
4. Datum nákupu se bere z faktury („Doručit do: …“).
5. **Hlídač zdražování:** pro každou položku se spočítá jednotková cena (cena / množství) a porovná se s průměrem všech dřívějších nákupů stejné položky v tabulce.
6. Všechny položky se připíšou jako nové řádky do tabulky `Grocery_tracker`.
7. Skript obnoví dva listy s kontingenčními tabulkami **Kategorie × Cena**:
   - **Podle nákupu:** jeden sloupec pro každý den nákupu,
   - **Podle měsíce:** útrata za kategorie po obdobích **od 15. do 14. dne dalšího měsíce**. Období se ukládá do sloupce `Období` v listu s daty a začátek jde změnit v konstantě `ZACATEK_OBDOBI`.

   Jsou to nativní kontingenční tabulky Google Sheets, takže se přepočítávají samy i při ruční úpravě dat.

Do tabulky se zapisují sloupce **Datum, Název, Kategorie, Množství, Jednotka, Cena (Kč), Trend, Období**. Řádky jednotlivých nákupů se střídavě podbarvují, aby bylo vidět, kde jeden nákup končí a další začíná.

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

### Výběr AI modelu

```bash
cp .env.example .env
```

Model se volí jedním řádkem v `.env`:

```bash
AI_MODEL=ollama/llama3.2:3b     # lokálně, zdarma
AI_MODEL=openai/gpt-4o-mini     # OpenAI API, placené
```

- **Ollama:** nainstaluj [Ollamu](https://ollama.com) a stáhni si model, např. `ollama pull llama3.2:3b`. Na 4GB grafiku se vejdou modely zhruba do 3–4B.
- **OpenAI:** do `.env` doplň i `OPENAI_API_KEY` z <https://platform.openai.com/api-keys>.

Když `AI_MODEL` chybí, použije se `ollama/llama3.2:3b`.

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
