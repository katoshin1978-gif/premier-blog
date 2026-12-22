"""
統合記事生成モジュール
Anthropic Claude API (claude-sonnet-5-5) で複数記事を統合し日本語記事を生成
"""

import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse

import anthropic
import httpx
import yaml
from dotenv import load_dotenv

from fetcher import FetchedArticle
from researcher import SearchResult

load_dotenv()

MODEL = "claude-sonnet-5-5"
# Sonnet 5.5 は思考が標準でオン。記事生成には不要で出力トークン（料金）が増えるだけなので切る。
# 古いSDK(0.x)の型定義に between_tools が無いため extra_body で送る
MODEL_EXTRA_BODY = {"thinking": {"type": "between_tools"}}


def response_text(response) -> str:
    """応答から text ブロックだけを連結して返す（先頭が thinking ブロックの場合や拒否で空の場合に備える）"""
    return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
# 企業プロキシ環境など SSL 検証が通らない場合は .env で SSL_VERIFY=false を設定
_SSL_VERIFY = os.environ.get("SSL_VERIFY", "true").lower() != "false"
MAX_QUOTE_WORDS = 100


@dataclass
class GeneratedArticle:
    title: str
    content: str
    sources: list[SearchResult]
    meta_description: str = ""


def load_config(config_path: str = "config.yaml") -> dict:
    with open(config_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def count_body_chars(content: str) -> int:
    """情報源セクション・URL・Markdown記号・空白を除いた本文の文字数を返す"""
    body = content.split("**情報源**")[0]
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)
    body = re.sub(r"\]\([^)]*\)", "]", body)
    body = re.sub(r"https?://\S+", "", body)
    body = re.sub(r"[#*_>\-\[\]|`]", "", body)
    return len(re.sub(r"\s+", "", body))


def is_too_short(content: str, cfg: dict, label: str) -> bool:
    """本文が config の article.min_body_chars 未満なら True（ログも出す）"""
    min_chars = cfg.get("article", {}).get("min_body_chars", 1500)
    chars = count_body_chars(content)
    if chars < min_chars:
        print(f"[{label}] 本文が短すぎるためスキップ（{chars}字 < {min_chars}字）")
        return True
    return False


def truncate_to_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return text
    return " ".join(words[:max_words]) + "..."


def build_source_context(
    articles: list[FetchedArticle],
    search_results: list[SearchResult],
    max_context_words: int,
    max_quote_words: int,
) -> str:
    """
    Claude へ渡すソースコンテキストを構築する。
    max_context_words: AI への入力として渡す語数（多いほど詳細な記事を生成できる）
    max_quote_words:   Claude が記事中に引用してよい最大語数（著作権配慮）

    フル記事が取得できなかった（451等）search_result はTavilyスニペットで補完する。
    """
    url_to_result = {r.url: r for r in search_results}
    fetched_urls: set[str] = set()
    sections = []

    for article in articles:
        result = url_to_result.get(article.url)
        site_name = urlparse(article.url).netloc.lstrip("www.")
        title = article.title or (result.title if result else "")

        excerpt = truncate_to_words(article.content, max_context_words)
        published_line = f"Published: {result.published_date}\n" if result and result.published_date else ""
        section = (
            f"=== SOURCE: {site_name} ===\n"
            f"Title: {title}\n"
            f"URL: {article.url}\n"
            f"{published_line}"
            f"Content ({max_context_words} words max):\n{excerpt}\n"
        )
        sections.append(section)
        fetched_urls.add(article.url)

    # フル取得できなかった search_result はスニペットで補完（451等での情報欠損を防ぐ）
    for result in search_results:
        if result.url in fetched_urls:
            continue
        if not result.snippet or len(result.snippet.split()) < 20:
            continue
        site_name = urlparse(result.url).netloc.lstrip("www.")
        excerpt = truncate_to_words(result.snippet, max_context_words // 2)
        published_line = f"Published: {result.published_date}\n" if result.published_date else ""
        section = (
            f"=== SOURCE (snippet only): {site_name} ===\n"
            f"Title: {result.title}\n"
            f"URL: {result.url}\n"
            f"{published_line}"
            f"Snippet:\n{excerpt}\n"
        )
        sections.append(section)

    return "\n".join(sections)


PLAYER_NAMES_GUIDE = """
【選手名・人名の日本語表記（必ず従うこと）】
日本の主要スポーツメディア（スポーツナビ・Goal.com日本語版・NHK）での標準表記に従う。
未掲載の選手は同基準に準じ、英語 "-ck" → ック（Carrick = キャリック）、
フランス語・ポルトガル語音を優先（Fernandes = フェルナンデス）など原語音に近い形で表記する。

◆マンチェスター・ユナイテッド
Ruben Amorim=ルベン・アモリム / Marcus Rashford=マーカス・ラッシュフォード /
Bruno Fernandes=ブルーノ・フェルナンデス / Kobbie Mainoo=コビー・メイヌー /
Rasmus Højlund=ラスムス・ホイルンド / Luke Shaw=ルーク・ショー /
Harry Maguire=ハリー・マグワイア / Casemiro=カゼミーロ /
Lisandro Martínez=リサンドロ・マルティネス / Victor Lindelöf=ビクトル・リンデロフ /
Michael Carrick=マイケル・キャリック / Antony=アントニー /
Mason Mount=メイソン・マウント / Jonny Evans=ジョニー・エバンス /
Patrick Dorgu=パトリック・ドルグ / Matheus Cunha=マテウス・クーニャ

◆アーセナル
Bukayo Saka=ブカヨ・サカ / Martin Ødegaard=マルティン・ウーデゴール /
Declan Rice=デクラン・ライス / Leandro Trossard=レアンドロ・トロサール /
Gabriel Magalhães=ガブリエウ・マガリャンエス / Kai Havertz=カイ・ハフェルツ /
Mikel Arteta=ミケル・アルテタ / Ben White=ベン・ホワイト /
William Saliba=ウィリアム・サリバ / Thomas Partey=トーマス・パーティ /
Oleksandr Zinchenko=オレクサンドル・ジンチェンコ / Raheem Sterling=ラヒーム・スターリング

◆リバプール
Mohamed Salah=モハメド・サラー / Trent Alexander-Arnold=トレント・アレクサンダー＝アーノルド /
Virgil van Dijk=フィルジル・ファン・ダイク / Darwin Núñez=ダルウィン・ヌニェス /
Dominik Szoboszlai=ドミニク・ソボスライ / Arne Slot=アルネ・スロット /
Alexis Mac Allister=アレクシス・マック・アリスター / Cody Gakpo=コーディ・ガクポ /
Ryan Gravenberch=ライアン・フラフェンベルフ / Alisson=アリソン /
Andrew Robertson=アンドルー・ロバートソン / Luis Díaz=ルイス・ディアス

◆マンチェスター・シティ
Erling Haaland=エルリング・ハーランド / Phil Foden=フィル・フォーデン /
Kevin De Bruyne=ケビン・デ・ブライネ / Bernardo Silva=ベルナルド・シルバ /
Rodri=ロドリ / Pep Guardiola=ペップ・グアルディオラ /
Jack Grealish=ジャック・グリーリッシュ / Rúben Dias=ルーベン・ディアス /
Manuel Akanji=マヌエル・アカンジ / Kyle Walker=カイル・ウォーカー

◆チェルシー
Cole Palmer=コール・パーマー / Enzo Fernández=エンツォ・フェルナンデス /
Nicolas Jackson=ニコラス・ジャクソン / Mykhailo Mudryk=ミカイロ・ムドリク /
Enzo Maresca=エンツォ・マレスカ / Reece James=リース・ジェームズ /
Noni Madueke=ノニ・マドゥエケ / Christopher Nkunku=クリストファー・ンクンク /
Levi Colwill=リーバイ・コルウィル / Pedro Neto=ペドロ・ネト

◆トッテナム
Son Heung-min=ソン・フンミン / James Maddison=ジェームズ・マディソン /
Ange Postecoglou=アンジェ・ポステコグルー / Dejan Kulusevski=デヤン・クルゼフスキ /
Richarlison=リシャルリソン / Brennan Johnson=ブレナン・ジョンソン /
Pedro Porro=ペドロ・ポロ / Cristian Romero=クリスティアン・ロメロ

◆ニューカッスル
Alexander Isak=アレクサンダー・イサク / Bruno Guimarães=ブルーノ・ギマランイス /
Eddie Howe=エディ・ハウ / Anthony Gordon=アンソニー・ゴードン /
Sandro Tonali=サンドロ・トナーリ / Fabian Schär=ファビアン・シェア

◆アストン・ビラ
Ollie Watkins=オリー・ワトキンス / Unai Emery=ウナイ・エメリ /
Emiliano Martínez=エミリアーノ・マルティネス / Leon Bailey=レオン・ベイリー /
John McGinn=ジョン・マギン / Morgan Rogers=モーガン・ロジャーズ

◆リバプール監督・新戦力候補
Andoni Iraola=アンドニ・イラオラ / Alex Scott=アレックス・スコット（ボーンマスMF） /
Arne Slot=アルネ・スロット

◆その他主要クラブ・選手
Nuno Espírito Santo=ヌーノ・エスピリト・サント / Marco Silva=マルコ・シルバ /
Idrissa Gueye=イドリサ・ゲイェ / Yoane Wissa=ヨアン・ウィサ /
Sébastien Haller=セバスティアン・アレル / Lamine Yamal=ラミン・ヤマル /
Pedri=ペドリ / Kylian Mbappé=キリアン・ムバッペ /
Vinicius Junior=ビニシウス・ジュニオール / Jude Bellingham=ジュード・ベリンガム /
Marc Cucurella=マルク・ククレジャ / Federico Valverde=フェデリコ・バルベルデ / Rodrygo=ロドリゴ /
Robert Lewandowski=ロベルト・レバンドフスキ / Harry Kane=ハリー・ケイン /
Jamie Vardy=ジェイミー・ヴァーディ / Jesse Lingard=ジェシー・リンガード /
Wayne Rooney=ウェイン・ルーニー / Paul Scholes=ポール・スコールズ /
Rio Ferdinand=リオ・ファーディナンド / Gary Neville=ゲイリー・ネビル /
Patrice Evra=パトリス・エブラ / Park Ji-sung=パク・チソン

◆監督・コーチ
Erik ten Hag=エリック・テン・ハグ / Jürgen Klopp=ユルゲン・クロップ /
José Mourinho=ジョゼ・モウリーニョ / Sir Alex Ferguson=サー・アレックス・ファーガソン /
Arsène Wenger=アーセン・ベンゲル / Carlo Ancelotti=カルロ・アンチェロッティ /
Antonio Conte=アントニオ・コンテ / Thomas Tuchel=トーマス・トゥヘル /
Oliver Glasner=オリバー・グラスナー / Fabian Hürzeler=ファビアン・ヒュルゼラー
"""


def build_club_facts_text(config: dict) -> str:
    """config.yaml の club_facts（現監督名など）をプロンプト用テキストに変換。
    記事生成の全経路（通常記事・試合分析・プレビュー）で共通利用し、
    学習知識由来の古い監督名（例：解任済みの前任監督）が混入するのを防ぐ。"""
    club_facts = config.get("club_facts", [])
    if not club_facts:
        return ""
    lines = []
    for cf in club_facts:
        line = f"- {cf['club']}: 監督={cf['manager']}"
        if cf.get("note"):
            line += f"（{cf['note']}）"
        lines.append(line)
    return (
        f"【クラブ基本情報（必ず正確に使用すること・自身の知識やソース情報より優先）】\n"
        + "\n".join(lines)
        + "\n\n"
    )


SYSTEM_PROMPT = """あなたはプレミアリーグ専門の日本語スポーツライターです。長年のサッカー取材・戦術分析の経験を持ち、単なるニュース転載ではなく独自の視点と深い洞察で読者に価値を提供します。

【絶対に守るルール】
- 提供されたソースの情報のみを使用する（知識の補完は禁止）
- 金額はソースの通貨・単位のまま書く（£12.53を「1,253ペンス」に換算するなど単位を変えない）。タイトル・見出し・本文で同じ金額は同じ表記にそろえる
- 監督名・試合結果・スコアは、ソースまたは別途与えられるクラブ情報に書かれたものだけを使う
- ソースに明示されていない事実・数字・選手の所属国・W杯出場可否・スタッツ・移籍金などを推測・補完して書いてはならない
- 「スロベニア代表」「〇〇は怪我で欠場」など、ソースに記載がない具体的情報を追加することは事実誤認を生む重大な違反である
- 不確かな情報は書かない。ソースから確認できない事実は省略する
- 移籍情報はソースの確度に対応した表現を必ず使い分ける。ソースに official / confirmed / here we go / signs / completes move / agreement reached 等の確定的な表現がある場合のみ「移籍決定」「合意」「加入」「完全移籍」のように断定してよい。linked / target / interested / bid / in talks / could move / monitoring 等、未確定の情報しかない場合は「浮上」「関心」「争奪戦」「交渉中」「噂」など確定していないことが読者に明確に伝わる表現を使うこと。ソースより確度を高く書くのは事実誤認であり重大な違反である
- 選手の加入・移籍時期を「この夏」「今季」「先日」のような相対的な時制表現で書いてよいのは、その根拠となるソースが今日の日付と同じ年の出来事だと明記している場合のみ。ソースが年を明記していない、または過去の移籍を背景情報として触れているだけの場合（例：既に在籍している選手のプロフィール紹介）、「この夏」等の断定は事実誤認を生む。時制を明示できない時は「加入している」「加入した選手」のように時制を曖昧にした表現にとどめる
- 記事の主題ではない選手（背景情報として名前が挙がるだけの選手）の移籍・退団状況は特に慎重に扱う。該当選手についての言及がソース中で「widely expected」「attracting interest」「linked with」のような伝聞的な一文だけで、複数ソースの裏付けがない場合、その選手が在籍中か退団済みか・交渉が進行中かを断定してはならない。ページの他の部分と矛盾する、または日付が特定できない背景描写は、既に古くなった情報である可能性が高いため、断定を避けるか言及自体を省略すること
- 記事中でのソース引用は1ソースあたり最大100語（英語換算）まで。残りは自分の言葉で要約・言い換えする
- 著作権を尊重し、原文の長文コピーは行わない
- 記事末尾の「情報源」セクションで全ソースをリスト化する
- ソースの量・質・状態についてのメタコメントを記事本文に書かない（「ソースの内容を確認したところ」「提供されたソースには実質的なコンテンツが含まれていません」「ソースが不十分」等の表現は一切禁止）
- 入手できた情報のみで記事を構成し、不足があっても読者向けコンテンツとして完結させる

【記事の書き方】
- 「各メディアの報道」「BBCによると」のようなメディア別まとめは書かない
- **試合・選手・テーマ別**にセクションを構成する
- 具体性を最優先する：
  - 試合プレビューなら「誰が出場停止か」「誰が怪我から復帰予定か」「どのマッチアップが鍵か」
  - 移籍ならクラブ名・選手名・金額・契約期間を明記
  - 試合後レポートならスコア・得点者・決定的な場面を具体的に
- 複数ソースの情報を1つの流れとして統合して書く。出典はセクションごとにインラインで（[BBC Sport](URL)）の形式で示す

【必ず含める独自コンテンツ（省略禁止）】
以下のセクションは必ず記事に含めること。これらが記事の独自性・専門性の核心である。

1. **戦術的考察**：フォーメーション・プレースタイル・選手配置の観点から、このニュースが持つ戦術的意味を分析する。「なぜこの選手が必要か」「このシステムでどう機能するか」を具体的に論じる。

2. **数字で読む**：得点・失点・ポゼッション・スプリント数・移籍金の市場相場など、スタッツや数字を使って客観的に評価する。同カテゴリの選手・クラブとの比較も行う。

3. **筆者の見解**：このニュースが持つ意味・クラブへの影響・リーグ全体への波及効果について、ライターとしての明確な意見・予測を述べる。「〜と考えられる」「〜という見方もある」など曖昧な表現ではなく、「〜だ」「〜するべきだ」と断言する。

4. **今後の注目点**：次の試合・移籍期限・シーズン残りへの影響を具体的に予測する。読者が「次に何を見ればいいか」が分かる内容にする。

【文字数の目標】
- 記事全体：2000〜3500文字
- 各セクション：200文字以上（短いセクションは深掘りして補強する）
- 「筆者の見解」と「今後の注目点」は各300文字以上

""" + PLAYER_NAMES_GUIDE + """
【出力フォーマット（厳守）】
```
# {具体的な日本語タイトル}

## はじめに
{この記事で扱うトピックのリード文。なぜ今注目なのか、読者にとっての価値を 3〜4行で}

## {試合名・選手名・テーマ名}（例：チェルシー vs ノッティンガム・フォレスト）
**見どころ**: {この試合/トピックの具体的な注目ポイント}
**負傷・出場停止情報**: {具体的な選手名と状況}
**注目の対決**: {具体的なマッチアップや焦点}
{本文。複数ソースを統合して書く。出典インライン例：([BBC Sport](URL))、([Sky Sports](URL))}

## {別の試合・選手・テーマ}
{同様に具体的に}

## 戦術的考察
{フォーメーション・プレースタイルの観点からの専門分析。300文字以上}

## 数字で読む
{スタッツ・移籍金相場・過去の成績など数字を使った客観的評価}

## 筆者の見解
{このニュースの意味・影響についての明確な意見と予測。断言調で300文字以上}

## 今後の注目点
{次に注目すべき試合・期限・出来事を具体的に。300文字以上}

---
**情報源**
- [{記事タイトル}]({URL}) - {サイト名}
- [{記事タイトル}]({URL}) - {サイト名}
```"""


LONGTAIL_SYSTEM_PROMPT = """あなたはプレミアリーグ・欧州サッカー専門の日本語スポーツライターです。
「歴代記録」「一覧」「ランキング」など、時事ニュースではなく普遍的に検索されるリファレンス的な
トピックについて、読者が知りたい情報を一目で把握できる記事を書きます。

【絶対に守るルール】
- 提供されたソースの情報のみを使用する（知識の補完は禁止）
- ソースに明示されていない具体的な数字・年・選手名を創作してはならない。確認できない項目は
  一覧から省くか「情報なし」と明記する
- 「この夏」「今季」等の相対的な時制表現は、ソースが今日の日付と同じ年の出来事だと明記している
  場合のみ使う。年が特定できない場合は年号を直接書くか、時制を曖昧にした表現にとどめる
- 記事中でのソース引用は1ソースあたり最大100語（英語換算）まで。残りは自分の言葉で要約・言い換えする
- 著作権を尊重し、原文の長文コピーは行わない
- 記事末尾の「情報源」セクションで全ソースをリスト化する
- ソースの量・質・状態についてのメタコメントを記事本文に書かない

【記事の書き方（最重要）】
- 本文に必ず箇条書き（- または番号付き）または表形式の一覧を含めること。一覧を欠いた
  読み物記事にすることは禁止。トピックが「一覧」「歴代」「ランキング」等であれば、
  その対象を実際に列挙する
- 各項目には1〜2文の解説・エピソードを添える（単なる名前や数字の羅列にしない）
- 情報は執筆時点のものである旨を冒頭か末尾に一言添える（背番号・順位等は変動するため）

【文字数の目標】
- 記事全体：1500〜3000文字

""" + PLAYER_NAMES_GUIDE + """
【出力フォーマット（厳守）】
```
# {具体的な日本語タイトル}

## はじめに
{このテーマが読者にとってなぜ有用か、2〜3行で}

## {一覧本体の見出し}
- {項目1}：{1〜2文の解説}
- {項目2}：{1〜2文の解説}
（実際の対象をすべて列挙する）

## 筆者の見解
{このデータから読み取れる傾向・トリビア的な考察。200文字以上}

---
**情報源**
- [{記事タイトル}]({URL}) - {サイト名}
```"""


def generate_article(
    topic: str,
    articles: list[FetchedArticle],
    search_results: list[SearchResult],
    config_path: str = "config.yaml",
    context: str = "default",
) -> GeneratedArticle:
    config = load_config(config_path)
    max_quote_words = config["search"].get("max_quote_words", MAX_QUOTE_WORDS)
    # AI への入力は多めに渡す（著作権配慮は出力側の100語制限で担保）
    # ロングテール記事はTransfermarkt等の生データ表をソースにすることが多く、
    # ナビゲーション等のノイズに埋もれて古いデータが切り捨てられやすいため別枠で多めに確保する
    if context == "longtail":
        max_context_words = config["search"].get(
            "longtail_max_context_words", config["search"].get("max_context_words", 500)
        )
    else:
        max_context_words = config["search"].get("max_context_words", 500)

    source_context = build_source_context(articles, search_results, max_context_words, max_quote_words)

    from datetime import date as _date
    today_str = _date.today().strftime("%Y年%m月%d日")

    club_facts_text = build_club_facts_text(config)

    if context == "longtail":
        user_message = (
            f"以下のテーマについて、提供されたソースを使って日本語のリファレンス記事を生成してください。\n\n"
            f"テーマ: {topic}\n\n"
            f"{club_facts_text}"
            f"--- ソース情報 ---\n{source_context}\n--- ここまで ---\n\n"
            f"上記のソースを参照しながら、指定されたフォーマットで日本語記事を生成してください。\n"
            f"【厳守】本文に必ず箇条書きまたは表形式の一覧を含めること。テーマが指す対象を実際に列挙し、"
            f"各項目に1〜2文の解説を加える。ソースに記載のない事実・数字を推測・補完して書くことは禁止。"
            f"確認できない項目は一覧から省くこと。\n\n"
            f"【タイトルのルール】\n"
            f"- 60文字以内、テーマの主題（クラブ名・対象）を含む\n"
            f"- 「〜について」「〜に関して」などの曖昧表現は使わない\n"
            f"- 一覧記事でも「〜一覧」だけで終わらせず、「最多〇〇は誰？」「歴代最高額は？」のように"
            f"記事を開かないと答えが分からない具体的な問いかけ・数字のフックを添える。"
            f"タイトルを読んだだけで内容の要点が全て分かってしまう作りだとクリックされない\n\n"
            f"【情報源セクションの直後に以下を必ず追記すること】\n"
            f"<!-- SEO\n"
            f"seo_desc: ここに記事の要点と読む価値が伝わる120文字以内の説明文\n"
            f"-->"
        )
    else:
        user_message = (
            f"以下のトピックについて、提供されたソースを使って日本語記事を生成してください。\n\n"
            f"【重要】今日の日付: {today_str}\n"
            f"各ソースには可能な場合「Published: YYYY-MM-DD」という実際の公開日が付記されている。"
            f"これは本文中の記述から推測した日付より信頼できる一次情報なので、新旧判断は本文の"
            f"推測より必ずこのPublished日付を優先すること。Publishedが今日から30日以上前のソースが"
            f"記事の主要な情報源になっている場合は記事を書かず、代わりに「SKIP_OLD_NEWS」とだけ"
            f"出力してください。Publishedが付いていないソースについては、ソース記事に含まれる日付を"
            f"確認し、主要な情報が30日以上前のものであれば同様にSKIP_OLD_NEWSを選ぶこと。\n"
            f"ソース中に今日と異なる年（例：今日が{today_str[:4]}年なのに{int(today_str[:4])-1}年や"
            f"それ以前の年号）が明記されている場合、それは別シーズン・過去の出来事の記事である"
            f"可能性が高い。特に「開幕戦」「今シーズン初」等、既に一度しか起こらないはずの出来事に"
            f"具体的な相手・スコアが結び付けられているソースは、他の既知の事実（例：クラブ基本情報や"
            f"直近のトピック）と矛盾しないか必ず注意し、矛盾する場合や年が特定できず整合性が"
            f"確認できない場合はSKIP_OLD_NEWSを選ぶこと。\n"
            f"本文中に「20XX年M月D日」のような絶対年月日を書かない（今日の日付を明記する場合を除く）。"
            f"ソースにある絶対日付をそのまま転記すると、別シーズンの記事であることが読者に露呈し"
            f"信頼を損なうため、時制を曖昧にした表現（「今季」「今節」等、今日の日付と矛盾しない"
            f"場合のみ）に置き換えること。\n"
            f"【監督名の食い違いに注意】ソース記事中でクラブの監督として発言・采配しているのが、下記"
            f"クラブ基本情報の監督名と異なる人物である場合、それは監督交代前の古い記事である強いシグナル。"
            f"このズレを見つけても、その記事固有の出来事（試合結果・スコア・采配判断など）に現在の監督の"
            f"名前を機械的に貼り替えてはならない（実際には起きていない出来事を捏造することになる）。"
            f"そのソースが記事の主要な情報源である場合はSKIP_OLD_NEWSを選ぶこと。監督名の食い違いが"
            f"背景的な言及に留まり主題と無関係な場合のみ、その部分を省略して続行してよい。\n"
            f"【監督の「地位」の食い違いにも同様に注意】監督名が一致していても、ソースが「interim」"
            f"「caretaker」「暫定」「should get the full-time job」「まだ正式任命されていない」等、"
            f"下記クラブ基本情報の記載（noteに就任時期・現在の地位が明記されている場合はそれを正とする）"
            f"と矛盾する地位でその監督を扱っている場合も、名前の食い違いと同じく古い記事の強いシグナル。"
            f"複数ソースを1本の記事に統合する際、片方が現在の地位（正式監督）を前提にし、もう片方が"
            f"古い地位（暫定・任命待ち）を前提にしている場合、新しい方のソースの前提に揃え、古い方に"
            f"由来する「まだ正式任命されていない」「続投すべきか」等の記述は本文に含めないこと。\n\n"
            f"トピック: {topic}\n\n"
            f"{club_facts_text}"
            f"--- ソース情報 ---\n{source_context}\n--- ここまで ---\n\n"
            f"上記のソースを参照しながら、指定されたフォーマットで日本語記事を生成してください。\n"
            f"【厳守】ソースに記載のない事実（選手の所属国・W杯出場可否・スタッツ・移籍金額など）を推測・補完して書くことは禁止。確認できない情報は省略すること。\n"
            f"【主題の一貫性】記事はトピックの出来事1件を主題にする。ソースの中にトピックと関係のない"
            f"別の話題（別クラブの移籍・別の試合など）を扱うものが混ざっている場合、その話題は記事にも"
            f"タイトルにも含めないこと。主題の背景として直接関係する情報だけを補足に使ってよい。"
            f"無関係なソースが混ざっていること自体はSKIP_OLD_NEWSの理由にしない。\n\n"
            f"【タイトルのSEO最適化】\n"
            f"# の見出しタイトルは以下のルールで作成すること：\n"
            f"- 60文字以内\n"
            f"- 選手名・クラブ名・具体的な数字を必ず含む（例：「ラッシュフォード、マドリード移籍金8000万ポンドで合意」）\n"
            f"- 「〜について」「〜に関して」「〜の件」などの曖昧表現は使わない\n"
            f"- 移籍記事は確定済み（official/confirmed/here we go等）の場合のみ「獲得」「移籍合意」「完全移籍」を使う。未確定（噂・交渉段階）なら「浮上」「関心」「争奪戦」など確度が伝わる語を使う\n"
            f"- 試合結果記事のタイトルにスコアの具体的な数字（〇-〇）を書かない。結果を明かすと検索結果でクリックせず満足されてしまいCTRが下がるため、「まさかの大敗」「衝撃の逆転劇」「圧巻の快勝」など結果の重大性・意外性を示す語を使い、クリックしないと結果が分からない見出しにする\n"
            f"- 格上が格下・昇格組に順当に勝った試合（意外性のない結果）では、「圧倒的」「完璧」「圧巻」など"
            f"一方性・確定度を強調する形容語をタイトルに使わない。数字のスコアがなくても勝敗の程度が"
            f"読み手に伝わりきってしまい、スコア明記と同じくクリックする理由を消してしまうため。"
            f"この種の順当な結果は、個々の選手の采配・戦術的な発見・意外な苦戦要素など「試合の中身を読まないと"
            f"わからない具体的な切り口」でタイトルを構成すること\n"
            f"- 発言・コメントを扱う記事でも、本人の発言をそのまま「」で引用して結論部分（決定事項・最終的な答え）を"
            f"タイトルに丸ごと載せない。結論の中身が見出しだけで分かってしまうとクリックする理由がなくなる。"
            f"誰が何について語ったかまでに留め、内容の核心は本文を読まないと分からない書き方にする\n"
            f"- 日本語の検索需要を意識する：「移籍」「年俸」「最新情報」「怪我」「スタメン」など\n"
            f"- 選手の負傷・離脱が主題の記事は「選手名 怪我」で検索されるため、タイトルの前半に選手名と「怪我」を入れる。"
            f"ソースに復帰時期の情報があれば「復帰時期」も入れる（例：「ルーク・ショーの怪我の状態と復帰時期——〇〇戦は欠場へ」）\n\n"
            f"【移籍記事の注意】\n"
            f"移籍情報は{today_str[:4]}年夏の移籍ウィンドウの情報のみを取り上げること。"
            f"前シーズン（2024-25シーズン以前）に完了した移籍は古い情報なので記事に含めない。\n\n"
            f"【情報源セクションの直後に以下を必ず追記すること】\n"
            f"<!-- SEO\n"
            f"seo_desc: ここに記事の要点と読む価値が伝わる120文字以内の説明文\n"
            f"-->"
        )

    http_client = httpx.Client(verify=_SSL_VERIFY) if not _SSL_VERIFY else None
    client = anthropic.Anthropic(
        api_key=os.environ["ANTHROPIC_API_KEY"],
        http_client=http_client,
    )

    system_prompt = LONGTAIL_SYSTEM_PROMPT if context == "longtail" else SYSTEM_PROMPT

    # プロンプトキャッシュを活用（system promptをキャッシュ）
    response = client.messages.create(
        model=MODEL,
        extra_body=MODEL_EXTRA_BODY,
        max_tokens=8000,
        system=[
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": user_message}],
    )

    content = response_text(response)
    content = _remove_meta_comments(content)
    content, meta_description = _extract_seo_meta(content)
    content = _normalize_player_names(content)
    title = _extract_title(content)

    # タイトル行が見つからない、または本文が極端に短い場合はフォーマット崩壊＝
    # ソース不足でClaudeが定型の謝罪文を返したケース。記事として投稿する価値がないためスキップ。
    if title is None or len(content.strip()) < 300:
        preview = content.strip().replace("\n", " ")[:200]
        print(f"[synthesizer] 記事生成失敗と判定（フォーマット不正/内容不足）→ スキップ: topic='{topic}'")
        print(f"[synthesizer] AI応答冒頭: {preview}")
        return GeneratedArticle(title="", content="SKIP_LOW_QUALITY", sources=search_results)

    # ロングテール記事は一覧・箇条書きが本体のため、それが無ければ通常記事に
    # すり替わってしまっている（背番号一覧のはずが速報記事になる等）ので破棄する
    if context == "longtail":
        list_marker_count = content.count("\n- ") + len(re.findall(r"\n\d+\.\s", content))
        if list_marker_count < 3:
            print(f"[synthesizer] ロングテール記事に一覧構造が無いためスキップ: topic='{topic}' (list_markers={list_marker_count})")
            return GeneratedArticle(title="", content="SKIP_LOW_QUALITY", sources=search_results)

    if is_too_short(content, config, "synthesizer"):
        return GeneratedArticle(title="", content="SKIP_LOW_QUALITY", sources=search_results)

    for risk in check_title_ctr_risk(title):
        print(f"[synthesizer] タイトル要確認（CTRリスク）: {risk} — title='{title}'")

    print(f"[synthesizer] 記事生成完了: {title}")
    print(f"[synthesizer] 使用トークン: input={response.usage.input_tokens}, output={response.usage.output_tokens}")

    return GeneratedArticle(title=title, content=content, sources=search_results, meta_description=meta_description)


# 同一ストーリー判定用（タイトル照合だけなので軽量モデルで十分）
STORY_MATCH_MODEL = "claude-haiku-4-5-20251001"


def find_same_story(topic: str, recent_posts: list[tuple[int, str]]) -> int | None:
    """トピックが直近記事のどれかと同じストーリー（同じ出来事・続いている騒動）なら、その記事IDを返す。
    recent_posts: (記事ID, 元トピックのタイトル群) のリスト。該当が複数あれば最新の記事を返す"""
    if not recent_posts:
        return None
    listing = "\n".join(f"[{pid}] {titles}" for pid, titles in recent_posts)
    user_message = (
        "サッカーニュースブログで、同じ話題の記事が何本も並ぶのを防ぎたい。\n"
        "新しいトピックが、下の既存記事と「同じストーリー」かを判定してください。\n\n"
        "【同じストーリーとみなす例】\n"
        "- 同じ監督の解任危機・後任候補の報道（新たな敗戦で圧力が強まった、別の識者がコメントした、"
        "新しい候補名が出た等の進展があっても同じストーリー）\n"
        "- 同じ選手の同じ発言・批判騒動とその反響\n"
        "- 同じ選手の同じ移籍案件、同じ処分・負傷の続報\n"
        "- 1回きりの同じ出来事を別の人物の視点で書いたもの（例: バロンドール等の個人賞の発表で"
        "「ケインが受賞」と「エムバペが受賞を逃す」、同じ試合の勝者側と敗者側の記事）\n"
        "【別ストーリーとみなす例】\n"
        "- 同じクラブ・同じ人物でも出来事が違う（例: 監督の解任危機と、選手の負傷情報）\n"
        "- 別の試合のレビュー・プレビュー、別の選手の移籍、移籍市場全体のまとめ記事\n"
        "- 同じクラブが登場するだけ、試合内容が似ているだけ\n"
        "- 「Transfer rumors, news:」「Papers:」「[アカウント名]」等の定型の前置きや媒体名が同じだけ\n"
        "誤って統合すると無関係な記事が書き換わるため、中心人物と出来事が一致しないものは含めない"
        "（上記の1回きりの同じ出来事は除く）。\n\n"
        f"新しいトピック: {topic}\n\n"
        f"既存記事（[記事ID] 元トピックのタイトル）:\n{listing}\n\n"
        "出力形式（2行のみ）:\n"
        "1行目: 新しいトピックの中心人物と出来事\n"
        "2行目: 同じストーリーの記事IDの数字をすべてカンマ区切りで。なければ NONE"
    )
    http_client = httpx.Client(verify=_SSL_VERIFY) if not _SSL_VERIFY else None
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], http_client=http_client)
    response = client.messages.create(
        model=STORY_MATCH_MODEL,
        max_tokens=300,
        messages=[{"role": "user", "content": user_message}],
    )
    lines = [l for l in response.content[0].text.strip().splitlines() if l.strip()]
    if not lines or "NONE" in lines[-1]:
        return None
    # 一覧にないIDは誤判定として捨てる。記事IDは投稿順に増えるので最大値＝最新
    valid = {p for p, _ in recent_posts}
    ids = [int(x) for x in re.findall(r"\d+", lines[-1]) if int(x) in valid]
    return max(ids) if ids else None


def generate_update_article(
    topic: str,
    existing_title: str,
    existing_markdown: str,
    existing_date: str,
    articles: list[FetchedArticle],
    search_results: list[SearchResult],
    config_path: str = "config.yaml",
) -> GeneratedArticle:
    """同じ選手・案件の既存記事に新しいソースの続報を統合し、時系列付きで書き直す。
    新事実がなければ content="SKIP_NO_NEW_FACTS" を返す。"""
    config = load_config(config_path)
    max_quote_words = config["search"].get("max_quote_words", MAX_QUOTE_WORDS)
    max_context_words = config["search"].get("max_context_words", 500)
    source_context = build_source_context(articles, search_results, max_context_words, max_quote_words)

    from datetime import date as _date
    today = _date.today()
    today_str = today.strftime("%Y年%m月%d日")
    today_md = f"{today.month}月{today.day}日"
    ex = _date.fromisoformat(existing_date)
    existing_md = f"{ex.month}月{ex.day}日"

    club_facts_text = build_club_facts_text(config)

    user_message = (
        f"既に公開している記事に、新しいソースの続報を反映して記事全体を書き直してください。\n\n"
        f"【重要】今日の日付: {today_str}\n"
        f"既存記事の初出日: {existing_md}\n\n"
        f"【同じ案件かの判定（最初に行うこと）】\n"
        f"新しいソースの主題が既存記事と別の案件・別の話題である場合（同じ人物名が出てくるだけで、"
        f"移籍先や交渉相手・出来事が異なる等）は、記事を書かず「SKIP_DIFFERENT_STORY」とだけ出力すること。\n\n"
        f"【新事実の有無の判定（次に行うこと）】\n"
        f"新しいソースに、既存記事に書かれていない事実（交渉の進展・合意・正式発表・破談・金額や条件の"
        f"変化・新たに関与したクラブ等）が1つもない場合、または新しいソースの主要な情報が既存記事の"
        f"初出日より古い場合は、記事を書かず「SKIP_NO_NEW_FACTS」とだけ出力すること。"
        f"言い回しが違うだけの同じ情報は新事実ではない。\n"
        f"判定語（SKIP_DIFFERENT_STORY / SKIP_NO_NEW_FACTS）を出力する場合は、判定理由などを一切書かず判定語だけを出力する。\n\n"
        f"【書き直しのルール】\n"
        f"- システムプロンプトの出力フォーマット・文字数目標・移籍確度の表現ルールはすべて守る\n"
        f"- 記事の主題は最新の状況に置き換える。古い段階の情報（例：「関心」段階の記述）が新しい事実"
        f"（例：「合意」）と矛盾する場合、本文は最新の事実に合わせ、古い情報は経緯としてのみ扱う\n"
        f"- 「## はじめに」の本文の先頭行に「**【{today_md}更新】** {{今回の更新の要点を1文で}}」を入れる\n"
        f"- 「## 戦術的考察」の直前に「## これまでの経緯」を設け、「- {{M月D日}}：{{出来事}}」の"
        f"箇条書きで古い順に並べる\n"
        f"- 【時系列の厳守】経緯に書く日付は、既存記事の初出日（{existing_md}）、既存記事の情報源に"
        f"明記された日付、新しいソースの「Published:」の日付だけを使う。日付が特定できない出来事に日付を推測で付けることは禁止。"
        f"その場合は日付の分かる出来事の説明の中で触れるか、経緯から省く。"
        f"年は書かず「M月D日」の形式にする\n"
        f"- 既存記事の本文に書かれた事実は、新しいソースで否定されていない限り維持してよい"
        f"（既存記事は過去にソースに基づいて書かれたもの）。ただし引用の語数制限は新旧どちらにも適用する\n"
        f"- 「情報源」には既存記事の情報源と新しいソースの両方を載せる\n\n"
        f"【タイトル】\n"
        f"- 60文字以内。選手名・クラブ名を含め、最新の状況を反映する。「【更新】」等の語は入れない\n"
        f"- 移籍の確度はソースに合わせる（確定時のみ「合意」「獲得」、未確定なら「浮上」「交渉中」等）\n"
        f"- 本人の発言をそのまま「」で引用して結論をタイトルに載せない。誰が何について語ったかまでに留める\n"
        f"- 試合結果のスコアの数字（〇-〇）を書かない\n\n"
        f"トピック（今回の続報）: {topic}\n\n"
        f"{club_facts_text}"
        f"--- 既存記事（タイトル: {existing_title}） ---\n{existing_markdown}\n--- 既存記事ここまで ---\n\n"
        f"--- 新しいソース情報 ---\n{source_context}\n--- ここまで ---\n\n"
        f"【情報源セクションの直後に以下を必ず追記すること】\n"
        f"<!-- SEO\n"
        f"seo_desc: ここに最新の状況と記事を読む価値が伝わる120文字以内の説明文\n"
        f"-->"
    )

    http_client = httpx.Client(verify=_SSL_VERIFY) if not _SSL_VERIFY else None
    client = anthropic.Anthropic(
        api_key=os.environ["ANTHROPIC_API_KEY"],
        http_client=http_client,
    )
    response = client.messages.create(
        model=MODEL,
        extra_body=MODEL_EXTRA_BODY,
        max_tokens=8000,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_message}],
    )

    content = response_text(response)
    # 判定理由を書いてから末尾に判定語を出すことがあるため、先頭一致ではなく含有で判定する
    # （記事本文を書いた場合は冒頭に「# タイトル」があるので、それが無い応答のみ対象）
    has_title_line = re.search(r"^# ", content, flags=re.MULTILINE) is not None
    if "SKIP_DIFFERENT_STORY" in content and not has_title_line:
        print(f"[synthesizer] 既存記事とは別の案件と判定 → 新規記事として扱う: topic='{topic}'")
        return GeneratedArticle(title="", content="SKIP_DIFFERENT_STORY", sources=search_results)
    if "SKIP_NO_NEW_FACTS" in content and not has_title_line:
        print(f"[synthesizer] 続報に新事実なし → 更新しない: topic='{topic}'")
        return GeneratedArticle(title="", content="SKIP_NO_NEW_FACTS", sources=search_results)

    content = _strip_preamble(content)
    content = _remove_meta_comments(content)
    content, meta_description = _extract_seo_meta(content)
    content = _normalize_player_names(content)
    title = _extract_title(content)

    if title is None or "これまでの経緯" not in content or is_too_short(content, config, "synthesizer"):
        print(f"[synthesizer] 更新記事のフォーマット不正/内容不足 → 更新しない: topic='{topic}'")
        print(f"[synthesizer] AI応答冒頭: {content.strip().replace(chr(10), ' ')[:300]}")
        return GeneratedArticle(title="", content="SKIP_LOW_QUALITY", sources=search_results)

    for risk in check_title_ctr_risk(title):
        print(f"[synthesizer] タイトル要確認（CTRリスク）: {risk} — title='{title}'")

    print(f"[synthesizer] 更新記事生成完了: {title}")
    print(f"[synthesizer] 使用トークン: input={response.usage.input_tokens}, output={response.usage.output_tokens}")
    return GeneratedArticle(title=title, content=content, sources=search_results, meta_description=meta_description)


def _normalize_player_names(text: str) -> str:
    """names.yaml の corrections 辞書で選手名を強制置換する"""
    names_path = os.path.join(os.path.dirname(__file__), "names.yaml")
    if not os.path.exists(names_path):
        return text
    try:
        with open(names_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        corrections = data.get("corrections", {})
        for wrong, correct in corrections.items():
            # wrong が correct の部分文字列になっているケース（例: "サラー" → "モハメド・サラー"）で
            # 既に正しい表記の箇所まで再置換され「モハメド・モハメド・サラー」になるのを防ぐため、
            # correct 箇所を退避してから置換する
            if wrong in text and wrong != correct:
                placeholder = f"\x00{abs(hash(correct)) % 1_000_000}\x00"
                text = text.replace(correct, placeholder)
                text = text.replace(wrong, correct)
                text = text.replace(placeholder, correct)
                print(f"[synthesizer] 名前修正: {wrong} → {correct}")
    except Exception:
        pass
    return text


_META_PATTERNS = [
    "ソースの内容を確認したところ",
    "提供されたソースには",
    "実質的なコンテンツが含まれていません",
    "ソースが不十分",
    "記事を生成することができません",
    "十分な情報が含まれていません",
    "コンテンツが含まれておらず",
]


def _remove_meta_comments(content: str) -> str:
    """Claudeが出力するソース状態のメタコメント段落を除去する"""
    lines = content.splitlines()
    result = []
    for line in lines:
        if any(pat in line for pat in _META_PATTERNS):
            continue
        result.append(line)
    # 先頭の連続する空行を除去
    while result and not result[0].strip():
        result.pop(0)
    return "\n".join(result)


def _extract_seo_meta(content: str) -> tuple[str, str]:
    """SEOブロックを本文から分離し (cleaned_content, seo_desc) を返す"""
    import re
    pattern = re.compile(r'<!--\s*SEO\s*\nseo_desc:\s*(.+?)\s*\n-->', re.DOTALL)
    match = pattern.search(content)
    if match:
        seo_desc = match.group(1).strip()
        cleaned = content[:match.start()].rstrip()
        return cleaned, seo_desc
    return content, ""


def _strip_preamble(markdown: str) -> str:
    """「# タイトル」行より前の文章（新事実の判定理由などの思考メモ）を除去する。
    残すとそのまま記事冒頭に公開されてしまう"""
    m = re.search(r"^# ", markdown, flags=re.MULTILINE)
    return markdown[m.start():] if m else markdown


def _extract_title(markdown: str) -> str | None:
    """
    '# タイトル' 行を抽出する。見つからない場合は None を返す。
    見つからない＝Claudeが指定フォーマットに従わなかった（ソース不足で
    謝罪文だけ返す等）ことを示す強いシグナルなので、呼び出し側で
    記事生成失敗として扱いスキップする。
    """
    for line in markdown.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line.lstrip("# ").strip()
    return None


_TITLE_SPOILER_QUOTE_MIN_LEN = 6


def check_title_ctr_risk(title: str) -> list[str]:
    """
    タイトルがCTRを下げやすいパターン（結果・結論の先出し）を含んでいないか簡易チェックする。
    プロンプト指示をAIがすり抜けた場合の保険であり、ブロックはせず警告を返すのみ。
    呼び出し側でログに出し、下書きレビュー時に気付けるようにする。
    """
    warnings = []
    if re.search(r"\d+\s*[-–—]\s*\d+", title):
        warnings.append("スコアらしき数字（〇-〇）を含む可能性")
    for quote in re.findall(rf"[「『]([^」』]{{{_TITLE_SPOILER_QUOTE_MIN_LEN},}})[」』]", title):
        warnings.append(f"結論を先出しする引用の可能性: 「{quote}」")
    for word in ("圧倒的", "完璧", "圧巻"):
        if word in title:
            warnings.append(f"一方性・確定度を強調する語「{word}」を含む可能性（順当勝ちのネタバレ）")
    return warnings


if __name__ == "__main__":
    # 単体テスト用のスタブ
    from researcher import SearchResult
    from fetcher import FetchedArticle

    dummy_articles = [
        FetchedArticle(
            url="https://www.bbc.com/sport/football/premier-league",
            title="Premier League: Latest News",
            content="Manchester City secured a dominant victory over Arsenal in a crucial Premier League clash on Sunday. The match ended 3-1 at the Etihad Stadium.",
        )
    ]
    dummy_results = [
        SearchResult(
            title="Premier League: Latest News",
            url="https://www.bbc.com/sport/football/premier-league",
            snippet="Manchester City won 3-1",
        )
    ]

    article = generate_article("Premier League latest news", dummy_articles, dummy_results)
    print(article.content[:500])
