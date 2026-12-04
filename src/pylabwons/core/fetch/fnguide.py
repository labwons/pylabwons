if not "SCHEMA" in globals():
    from pylabwons.schema import fnguide as SCHEMA
from functools import cached_property
from io import StringIO
from lxml import html
from pandas import DataFrame, Series
from typing import List, Union
import numpy as np
import pandas as pd
import random, requests, time


class FnGuide_deprecated:

    def __init__(self, ticker: str):
        self.URL = SCHEMA.URLS(ticker)
        self.ticker = ticker
        return

    @staticmethod
    def _fetch(url: str, encoding: str = "utf-8") -> requests.Response:
        session = requests.Session()

        for attempt in range(5):
            try:
                resp = session.get(url, headers=SCHEMA.HEADER, timeout=(3, 10))
                if resp.status_code == 200:
                    resp.encoding = encoding
                    return resp

                if resp.status_code in (502, 503, 504):
                    time.sleep(3 + random.random() * 5)
                    continue

                if resp.status_code in (403, 429):
                    raise PermissionError(f"Blocked: {resp.status_code}")

            except requests.RequestException:
                time.sleep(3 + random.random() * 5)
        raise ConnectionError(f"Failed to fetch after retries: {url}")
    
    @staticmethod
    def _separate_confirmed_estimated(st: DataFrame):
        """
        잠정 실적(P)이 존재하는 경우 잠정 실적을 확정 실적에 준하여 계산에 사용
        """
        _confirmed = st[~st.index.str.contains(r"\(|\)")].copy()
        _estimated = st[~st.index.isin(_confirmed.index)].copy()
        if _estimated.index[0].endswith('(P)'):
            prov = _estimated.iloc[[0]].copy()  # 최근 잠정 실적
            _confirmed = pd.concat([_confirmed, prov], axis=0)
            _estimated.drop(index=_estimated.index[0], inplace=True)
        return _confirmed, _estimated

    @staticmethod
    def _typecast(value: str) -> Union[int, float, str]:
        if str(value) in ['', ' ', '-', 'nan', '완전잠식', "N/A(IFRS)"]:
            return np.nan

        value = str(value) \
            .replace(" ", "") \
            .replace("%", "") \
            .replace(",", "")
        if any([c in value for c in ['/', '*']]) or all([c.isalpha() for c in value]):
            return value
        value = value.lower()
        if not any([char.isdigit() for char in value]):
            return np.nan
        return float(value) if "." in value or "-" in value else int(value)

    def _src2statement(self, src: DataFrame) -> DataFrame:
        data = src.set_index(keys=[src.columns[0]])
        if isinstance(data.columns[0], tuple):
            data.columns = data.columns.droplevel()
        else:
            data.columns = data.iloc[0]
            data = data.drop(index=data.index[0])
        data = data.T
        data.index.name = '기말'
        data.index = [
            idx.replace("(E) : Estimate 컨센서스, 추정치 ", "").replace("(P) : Provisional 잠정실적 ", "")
            for idx in data.index
        ]
        data.columns.name = None
        data = data.map(self._typecast) \
            .drop(columns=[col for col in data.columns if "발표기준" in col]) \
            .rename(columns={col: col[:col.find("(")] if "(" in col else col for col in data.columns})
        return data
    
    def _statement2numbers(self, yy: DataFrame, qq: DataFrame) -> Series:

        def __growth(arr: np.ndarray):
            if abs(arr[0]) <= 0.1:
                return np.nan
            if arr[0] < 0 < arr[-1]:
                return 9999.9999  # 흑자 전환
            if arr[0] > 0 > arr[-1]:
                return -9999.9999  # 적자 전환
            if arr[0] < 0 and arr[-1] < 0:
                return -9999.9998  # 적자 지속
            return round(100 * (arr[-1] - arr[0]) / abs(arr[0]), 2)

        def __payout_ratio(arr: np.ndarray):
            shares, dps, net_profit = arr
            if net_profit <= 0:
                return np.nan
            return round(100 * (1000 * shares) * dps / (net_profit * 1e+8), 2)

        # 확정 실적과 추정/잠정 실적 분리
        confirmed_yy, estimated_yy = self._separate_confirmed_estimated(yy)
        confirmed_qq, _ = self._separate_confirmed_estimated(qq)
        trailing = confirmed_qq.iloc[-4:].sum()

        # 매출처 이름
        sales_col = confirmed_yy.columns[0]
        fiscal_month = confirmed_yy.index[-1]

        # 영업이익률 계산 일원화
        confirmed_yy['영업이익률'] = round(100 * confirmed_yy['영업이익'] / confirmed_yy[sales_col], 2)
        confirmed_qq['영업이익률'] = round(100 * confirmed_qq['영업이익'] / confirmed_qq[sales_col], 2)
        estimated_yy['영업이익률'] = round(100 * estimated_yy['영업이익'] / estimated_yy[sales_col], 2)

        # 계산용 데이터
        # - 정적 데이터: 확정/잠정 실적 + 추정 실적 1개년
        # - 동적 데이터: 확정/잠정 실적 + 추정 실적 1개년에 대한 변화율
        #   @[{"매출", "이자수익", "보험수익"}, "영업이익", "당기순이익",
        #     "자산총계", "부채총계", "영업이익률", "EPS", "DPS"]
        columns = SCHEMA.KEY_CHANGE_RATE.copy()
        columns.update({sales_col: "revenue", "배당성향": "payoutRatio"})

        static = pd.concat([confirmed_yy, estimated_yy.iloc[[0]]])

        # 배당성향 계산
        # - 잠정 실적에 DPS가 존재하는 경우, 직전 확정 실적과 최근 4분기 합산 DPS 중 큰 값으로 대체
        if fiscal_month.endswith('(P)') and not pd.isna(static.at[fiscal_month, 'DPS']):
            static.at[fiscal_month, 'DPS'] \
                = max(static.at[confirmed_yy.index[-2], 'DPS'], trailing['DPS'])
        static['발행주식수'] = static['발행주식수'].ffill()
        static['배당성향'] = static[['발행주식수', 'DPS', '당기순이익']].apply(__payout_ratio, axis=1, raw=True)

        # 변화율(성장률) 계산
        # - 잠정 실적이 존재하는 경우, 결측치는 직전 확정실적으로 대체
        dynamic_fiscal = static[columns.keys()] \
            .rename(columns=columns) \
            .rolling(2) \
            .apply(__growth, raw=True) \
            .replace({9999.9999: "흑자전환", -9999.9999: "적자전환", -9999.9998: "적자지속"})
        if fiscal_month.endswith('(P)'):
            rebase = static.ffill().copy()
        else:
            rebase = static.copy()
        dynamic_estimated = rebase[columns.keys()] \
            .rename(columns=columns) \
            .rolling(2) \
            .apply(__growth, raw=True) \
            .replace({9999.9999: "흑자전환", -9999.9999: "적자전환", -9999.9998: "적자지속"})
        yoy = confirmed_qq[[c for c in columns if c in confirmed_qq.columns]] \
            .rename(columns=columns) \
            .rolling(5) \
            .apply(__growth, raw=True) \
            .replace({9999.9999: "흑자전환", -9999.9999: "적자전환", -9999.9998: "적자지속"}) \
            .iloc[-1][['revenue', 'profit', 'netProfit', 'profitRate', 'eps']]
        yoy.index = [f'yoy{col[0].upper()}{col[1:]}' for col in yoy.index]

        # 최근 4분기 합산 실적 및 최근 결산년도 주요 확정 실적 취합
        # - 최근 결산년도 EPS는 별도 계산
        # - 결측치는 직전 회계년도 실적으로 대체
        fiscal = static.loc[fiscal_month].copy()
        fiscal = fiscal.combine_first(static.loc[confirmed_yy.index[-2]])
        data = Series(data=dict(
            trailingRevenue=trailing[sales_col],
            trailingProfit=trailing['영업이익'],
            trailingNetProfit=trailing['당기순이익'],
            trailingProfitRate=100 * trailing['영업이익'] / trailing[sales_col] if trailing[sales_col] > 0 else np.nan,
            trailingEps=trailing['EPS'],
            fiscalMonth=fiscal.name,
            fiscalRevenue=fiscal[sales_col],
            fiscalProfit=fiscal['영업이익'],
            fiscalNetProfit=fiscal['당기순이익'],
            fiscalAsset=fiscal['자산총계'],
            fiscalCapital=fiscal['자본총계'],
            fiscalDebt=fiscal['부채총계'],
            fiscalDebtRatio=fiscal['부채비율'],
            fiscalRetentionRate=fiscal['유보율'],
            fiscalProfitRate=100 * fiscal['영업이익'] / fiscal[sales_col] if fiscal[sales_col] > 0 else np.nan,
            fiscalDps=fiscal['DPS'],
            # fiscalEps=fiscal['EPS'], # 직전 EPS 별도 계산 (중복 방지)
            fiscalDividendYield=fiscal['배당수익률'],
            fiscalPayoutRatio=fiscal['배당성향'],
            returnOnAsset=fiscal['ROA'],
            returnOnEquity=fiscal['ROE'],
        ))
        fiscal_pct = dynamic_fiscal.loc[fiscal_month]
        fiscal_pct = fiscal_pct.combine_first(dynamic_fiscal.loc[confirmed_yy.index[-2]])
        for col in columns.values():
            data[f'fiscal{col[0].upper() + col[1:]}Growth'] = fiscal_pct[col]
        for i, val in yoy.items():
            data[i] = val

        # 최근 추정년도 기준 실적
        data['estimatedMonth'] = est = estimated_yy.index[0]
        estimated = static.loc[est]
        for key, col in columns.items():
            if col == 'eps':
                continue  # @estimation과 중복 방지
            data[f'estimated{col[0].upper() + col[1:]}'] = estimated[key]

        estimated_pct = dynamic_estimated.loc[est]
        for col in columns.values():
            data[f'estimated{col[0].upper() + col[1:]}Growth'] = estimated_pct[col]

        return data

    @cached_property
    def _snapshot_text(self) -> str:
        return self._fetch(self.URL.SNAPSHOT).text

    @cached_property
    def _snapshot_tables(self) -> List[DataFrame]:
        return pd.read_html(StringIO(self._snapshot_text), header=0, displayed_only=False)

    @property
    def annual_statement(self) -> DataFrame:
        return self.annual_statement_consolidate if self.gb == 'D' else self.annual_statement_separate

    @cached_property
    def annual_statement_consolidate(self) -> DataFrame:
        if len(self._snapshot_tables) == 17:
            n = 11
        elif len(self._snapshot_tables) == 15:
            n = 9
        else:
            raise IndexError(f"Unexpected number of snapshot tables for {self.ticker}")
        return self._src2statement(self._snapshot_tables[n])
    
    @cached_property
    def annual_statement_confirmed(self) -> DataFrame:
        confirmed, _ = self._separate_confirmed_estimated(self.annual_statement)
        return confirmed
    
    @cached_property
    def annual_statement_estimated(self) -> DataFrame:
        _, estimated = self._separate_confirmed_estimated(self.annual_statement)
        return estimated

    @cached_property
    def annual_statement_separate(self) -> DataFrame:
        if len(self._snapshot_tables) == 17:
            n = 14
        elif len(self._snapshot_tables) == 15:
            n = 12
        else:
            raise IndexError(f"Unexpected number of snapshot tables for {self.ticker}")
        return self._src2statement(self._snapshot_tables[n])

    @cached_property
    def date(self) -> str:
        return html.fromstring(self._snapshot_text).xpath('//span[@class="date"]//text()')[0][1:-1].replace("/", "")

    @cached_property
    def estimation(self) -> Series:
        if len(self._snapshot_tables) == 17:
            n = 7
        elif len(self._snapshot_tables) == 15:
            n = 5
        else:
            raise IndexError(f"Unexpected number of snapshot tables for {self.ticker}")
        data = self._snapshot_tables[n].rename(columns=SCHEMA.LABEL_ESTIMATION).T[0]
        return data.map(self._typecast)

    @cached_property
    def gb(self) -> str:
        sy = self.annual_statement_separate
        cy = self.annual_statement_consolidate
        sq = self.quarter_statement_separate
        cq = self.quarter_statement_consolidate
        if (sy.count().sum() > cy.count().sum()) or (sq.count().sum() > cq.count().sum()):
            return 'B'  # 별도
        else:
            return 'D'  # 연결

    @property
    def quarter_statement(self) -> DataFrame:
        return self.quarter_statement_consolidate if self.gb == 'D' else self.quarter_statement_separate

    @cached_property
    def quarter_statement_consolidate(self) -> DataFrame:
        if len(self._snapshot_tables) == 17:
            n = 12
        elif len(self._snapshot_tables) == 15:
            n = 10
        else:
            raise IndexError(f"Unexpected number of snapshot tables for {self.ticker}")
        return self._src2statement(self._snapshot_tables[n])
    
    @cached_property
    def quarter_statement_confirmed(self) -> DataFrame:
        confirmed, _ = self._separate_confirmed_estimated(self.quarter_statement)
        return confirmed
    
    @cached_property
    def quarter_statement_estimated(self) -> DataFrame:
        _, estimated = self._separate_confirmed_estimated(self.quarter_statement)
        return estimated

    @cached_property
    def quarter_statement_separate(self) -> DataFrame:
        if len(self._snapshot_tables) == 17:
            n = 15
        elif len(self._snapshot_tables) == 15:
            n = 13
        else:
            raise IndexError(f"Unexpected number of snapshot tables for {self.ticker}")
        return self._src2statement(self._snapshot_tables[n])

    @cached_property
    def numbers(self) -> Series:
        table = self._snapshot_tables[0]
        fifty_two_weeks = table.iloc[0, 1].replace(' ', '').split("/")
        shares_outstanding = table.iloc[5, 1].replace(' ', '').split('/')
        float_shares = table.iloc[6, 1].replace(' ', '').split('/')

        data = Series(data=dict(
            numbersDate=self.date,
            close=table.columns[1].replace(' ', '').split("/")[0],
            fiftyTwoWeekHigh=fifty_two_weeks[0],
            fiftyTwoWeekLow=fifty_two_weeks[1],
            foreignRate=table.iloc[1, 3],
            beta=table.iloc[2, 3],
            sharesOutstanding=shares_outstanding[0],
            sharesPreferred=shares_outstanding[1],
            sharesFloating=float_shares[0],
            sharesFloatingRate=float_shares[1],
            ifrsType=self.gb if not self.ticker in SCHEMA.NUMBER_EXCEPTION else np.nan,
        ))

        tree = html.fromstring(self._snapshot_text)
        for dl in tree.xpath('//div[@id="corp_group2"]/dl'):
            key = "".join(dl.xpath('.//a[contains(@class, "tip_in")]//text()')).strip()
            if key == "PER":
                data['fiscalPe'] = dl.xpath('./dd/text()')[0].strip()
            if key == "12M PER":
                data['forwardPe'] = dl.xpath('./dd/text()')[0].strip()
            if key == "업종 PER":
                data['industryPe'] = dl.xpath('./dd/text()')[0].strip()
            if key == "PBR":
                data['fiscalPriceToBook'] = dl.xpath('./dd/text()')[0].strip()
        data = data.map(self._typecast)

        if data.fiscalPe > 0:
            data['fiscalEps'] = round(data.close / data.fiscalPe, 2)
        data['forwardEps'] = round(data.close / data.forwardPe, 2) if data.forwardPe > 0 else np.nan
        if not self.ticker in SCHEMA.NUMBER_EXCEPTION:
            data = pd.concat([
                data,
                self.estimation,
                self._statement2numbers(self.annual_statement, self.quarter_statement)
            ])
        data.name = self.ticker
        if not data.index.is_unique:
            data = data.sort_values(na_position='last') \
                .groupby(level=0) \
                .head(1)
        return data


_SESSION: requests.Session = None


class FnGuide:
    """
    FnGuide Company Guide (신규: https://wcomp.fnguide.com)
    기존 사이트(comp.fnguide.com) 대응 구현은 FnGuide_deprecated 에 보존되어 있음
    """

    LABEL_PRICE = {
        "close": "종가/",
        "fiftyTwoWeek": "52주.최고가",
        "foreignRate": "외국인지분율",
        "beta": "52주베타",
        "sharesOutstanding": "발행주식수",
        "sharesFloating": "유동주식수",
    }
    LABEL_RELATIVE = {
        "fiscalPe": "PER",
        "forwardPe": "PER(Fwd.12M)",
        "industryPe": "업종 PER",
        "fiscalPriceToBook": "PBR",
    }

    def __init__(self, ticker: str):
        self.URL = SCHEMA.URLS_WCOMP(ticker)
        self.ticker = ticker
        return

    @staticmethod
    def _session() -> requests.Session:
        global _SESSION
        if _SESSION is None:
            _SESSION = requests.Session()
            _SESSION.headers.update(SCHEMA.HEADER_WCOMP)
        return _SESSION

    @staticmethod
    def _fetch(url: str, params: dict = None, encoding: str = "utf-8") -> requests.Response:
        session = FnGuide._session()

        for attempt in range(5):
            try:
                resp = session.get(url, params=params, timeout=(3, 10))
                if resp.status_code == 200:
                    resp.encoding = encoding
                    return resp

                if resp.status_code in (502, 503, 504):
                    time.sleep(3 + random.random() * 5)
                    continue

                if resp.status_code in (403, 429):
                    raise PermissionError(f"Blocked: {resp.status_code}")

            except requests.RequestException:
                time.sleep(3 + random.random() * 5)
        raise ConnectionError(f"Failed to fetch after retries: {url}")

    @staticmethod
    def _separate_confirmed_estimated(st: DataFrame):
        """
        잠정 실적(P)이 존재하는 경우 잠정 실적을 확정 실적에 준하여 계산에 사용
        """
        _confirmed = st[~st.index.str.contains(r"\(|\)")].copy()
        _estimated = st[~st.index.isin(_confirmed.index)].copy()
        if _estimated.index[0].endswith('(P)'):
            prov = _estimated.iloc[[0]].copy()  # 최근 잠정 실적
            _confirmed = pd.concat([_confirmed, prov], axis=0)
            _estimated.drop(index=_estimated.index[0], inplace=True)
        return _confirmed, _estimated

    @staticmethod
    def _typecast(value: str) -> Union[int, float, str]:
        if str(value) in ['', ' ', '-', 'nan', 'None', '완전잠식', "N/A(IFRS)", 'N/A']:
            return np.nan

        value = str(value) \
            .replace(" ", "") \
            .replace("\xa0", "") \
            .replace("%", "") \
            .replace(",", "")
        if any([c in value for c in ['/', '*']]) or all([c.isalpha() for c in value]):
            return value
        value = value.lower()
        if not any([char.isdigit() for char in value]):
            return np.nan
        return float(value) if "." in value or "-" in value else int(value)

    @staticmethod
    def _split(value, counts: int = 2) -> List[str]:
        values = str(value).replace(" ", "").replace("\xa0", "").split("/")
        return (values + [np.nan for _ in range(counts)])[:counts]

    @cached_property
    def _snapshot_text(self) -> str:
        return self._fetch(self.URL.SNAPSHOT).text

    @cached_property
    def _snapshot_tree(self):
        return html.fromstring(self._snapshot_text)

    def _financial(self, consol_typ: str = 'M', freq_typ: str = 'A') -> DataFrame:
        """재무 하이라이트 (연간/분기, 연결/별도) 조회"""
        response = self._fetch(self.URL.FINANCIAL, params={'consol_typ': consol_typ, 'freq_typ': freq_typ})
        dataset = response.json().get('dataset') or {}
        if not dataset.get('data') or any(header.get('YYMM') is None for header in dataset.get('header', [])):
            raise ValueError(f"No financial statement: {self.ticker}")

        labels, codes = [], []
        for header in dataset['header']:
            label = header['YYMM']
            estimate = str(header.get('EP_CHK')).strip()
            if estimate == 'E':
                label += '(E)'  # 추정치
            elif estimate == 'P':
                label += '(P)'  # 잠정실적
            labels.append(label)
            codes.append(header['CD'])

        names, items = [], []
        for item in dataset['data']:
            name = item['NAME'].strip()
            if name in names:
                continue
            names.append(name)
            items.append(item)

        data = DataFrame(
            data=[[item.get(code) for code in codes] for item in items],
            index=names,
            columns=labels,
            dtype=object,
        ).T
        data.index.name = '기말'
        data.columns.name = None
        data = data.map(self._typecast).apply(pd.to_numeric, errors='coerce')

        # 영업이익은 표준화 값, 추정치는 발표기준 값만 제공되는 경우가 있음
        if '영업이익(발표기준)' in data.columns and '영업이익' in data.columns:
            data['영업이익'] = data['영업이익'].combine_first(data['영업이익(발표기준)'])
        data = data.drop(columns=[col for col in data.columns if '발표기준' in col])
        data = data.rename(columns=SCHEMA.RENAME_FINANCIAL)
        if '발행주식수' in data.columns:
            data['발행주식수'] = data['발행주식수'] / 1000  # 단위: 천주 (기존 스키마 유지)
        return data

    @cached_property
    def annual_statement_consolidate(self) -> DataFrame:
        return self._financial(consol_typ='C', freq_typ='Y')

    @cached_property
    def annual_statement_separate(self) -> DataFrame:
        return self._financial(consol_typ='P', freq_typ='Y')

    @cached_property
    def quarter_statement_consolidate(self) -> DataFrame:
        return self._financial(consol_typ='C', freq_typ='Q')

    @cached_property
    def quarter_statement_separate(self) -> DataFrame:
        return self._financial(consol_typ='P', freq_typ='Q')

    @cached_property
    def gb(self) -> str:
        def __count(statement: str) -> int:
            try:
                return int(getattr(self, statement).count().sum())
            except ValueError:
                return -1  # 재무제표 미제공

        sy = __count('annual_statement_separate')
        cy = __count('annual_statement_consolidate')
        sq = __count('quarter_statement_separate')
        cq = __count('quarter_statement_consolidate')
        if (sy > cy) or (sq > cq):
            return 'B'  # 별도
        else:
            return 'D'  # 연결

    @property
    def annual_statement(self) -> DataFrame:
        return self.annual_statement_consolidate if self.gb == 'D' else self.annual_statement_separate

    @cached_property
    def annual_statement_confirmed(self) -> DataFrame:
        confirmed, _ = self._separate_confirmed_estimated(self.annual_statement)
        return confirmed

    @cached_property
    def annual_statement_estimated(self) -> DataFrame:
        _, estimated = self._separate_confirmed_estimated(self.annual_statement)
        return estimated

    @property
    def quarter_statement(self) -> DataFrame:
        return self.quarter_statement_consolidate if self.gb == 'D' else self.quarter_statement_separate

    @cached_property
    def quarter_statement_confirmed(self) -> DataFrame:
        confirmed, _ = self._separate_confirmed_estimated(self.quarter_statement)
        return confirmed

    @cached_property
    def quarter_statement_estimated(self) -> DataFrame:
        _, estimated = self._separate_confirmed_estimated(self.quarter_statement)
        return estimated

    @cached_property
    def date(self) -> str:
        return self._snapshot_tree.xpath('//span[@class="date"]//text()')[0][1:-1].replace("/", "")

    @cached_property
    def estimation(self) -> Series:
        for table in self._snapshot_tree.xpath('//table'):
            labels = [' '.join(th.text_content().split()) for th in table.xpath('./thead//th')]
            if not {'투자의견', '목표주가'}.issubset(labels):
                continue
            rows = table.xpath('./tbody/tr')
            values = [' '.join(td.text_content().split()) for td in rows[0].xpath('./td')] if rows else []
            if len(values) == len(labels):
                data = Series(data={
                    SCHEMA.LABEL_ESTIMATION[label]: value
                    for label, value in zip(labels, values)
                    if label in SCHEMA.LABEL_ESTIMATION
                })
                return data.reindex(list(SCHEMA.LABEL_ESTIMATION.values())).map(self._typecast)
            break  # 투자의견 데이터 없음 (ex. "관련 데이터가 없습니다.")
        return Series(data={key: np.nan for key in SCHEMA.LABEL_ESTIMATION.values()}, dtype=object)

    @cached_property
    def _price_cells(self) -> dict:
        tables = self._snapshot_tree.xpath('//table[contains(@class, "table-hb")]')
        if not tables:
            return {}
        cells = {}
        for tr in tables[0].xpath('./tbody/tr'):
            children = tr.xpath('./th|./td')
            for th, td in zip(children[::2], children[1::2]):
                cells[' '.join(th.text_content().split())] = ' '.join(td.text_content().split())
        return cells

    def _price(self, key: str):
        prefix = self.LABEL_PRICE[key]
        for label, value in self._price_cells.items():
            if label.startswith(prefix):
                return value
        return np.nan

    @cached_property
    def _relative_cells(self) -> dict:
        cells = {}
        for ul in self._snapshot_tree.xpath('//div[@id="corp_group2"]/ul'):
            items = ul.xpath('./li')
            if len(items) < 2:
                continue
            buttons = items[0].xpath('.//button[contains(@class, "tip_in")]')
            label = ' '.join(buttons[0].text_content().split()) if buttons else ''
            if label:
                cells[label] = ' '.join(items[1].text_content().split())
        return cells

    def _relative(self, key: str):
        label = self.LABEL_RELATIVE[key].replace(" ", "")
        cells = {_label.replace(" ", ""): value for _label, value in self._relative_cells.items()}
        if label in cells:
            return cells[label]
        for _label, value in cells.items():
            if _label.startswith(label):
                return value
        return np.nan

    @cached_property
    def numbers_deprecated(self) -> Series:
        """기존 구현 (보존용).

        재무제표 미제공 종목에서 `_statement2numbers()` 가 ValueError 를 내면
        스냅샷에서 이미 파싱한 종가·52주 고저·PER·PBR·유동주식까지 통째로 유실된다.
        실제 호출은 수정 구현 `numbers` 를 사용한다.
        """
        close = self._split(self._price('close'))[0]
        high, low = self._split(self._price('fiftyTwoWeek'))
        outstanding, preferred = self._split(self._price('sharesOutstanding'))
        floating, floating_rate = self._split(self._price('sharesFloating'))

        data = Series(data=dict(
            numbersDate=self.date,
            close=close,
            fiftyTwoWeekHigh=high,
            fiftyTwoWeekLow=low,
            foreignRate=self._price('foreignRate'),
            beta=self._price('beta'),
            sharesOutstanding=outstanding,
            sharesPreferred=preferred,
            sharesFloating=floating,
            sharesFloatingRate=floating_rate,
            ifrsType=self.gb if not self.ticker in SCHEMA.NUMBER_EXCEPTION else np.nan,
            fiscalPe=self._relative('fiscalPe'),
            forwardPe=self._relative('forwardPe'),
            industryPe=self._relative('industryPe'),
            fiscalPriceToBook=self._relative('fiscalPriceToBook'),
        ))
        data = data.map(self._typecast)

        if data.fiscalPe > 0:
            data['fiscalEps'] = round(data.close / data.fiscalPe, 2)
        data['forwardEps'] = round(data.close / data.forwardPe, 2) if data.forwardPe > 0 else np.nan
        if not self.ticker in SCHEMA.NUMBER_EXCEPTION:
            data = pd.concat([
                data,
                self.estimation,
                self._statement2numbers(self.annual_statement, self.quarter_statement)
            ])
        data.name = self.ticker
        if not data.index.is_unique:
            data = data.sort_values(na_position='last') \
                .groupby(level=0) \
                .head(1)
        return data

    @cached_property
    def numbers_snapshot(self) -> Series:
        """스냅샷·컨센서스 지표만 취합 (재무제표 미제공 종목용).

        종가/52주 최고·최저/외국인지분율/베타/발행·유동주식수/PER·PBR/컨센서스는
        스냅샷 페이지만으로 확보되므로, 재무제표가 없어도 이 값들은 유지한다.
        """
        close = self._split(self._price('close'))[0]
        high, low = self._split(self._price('fiftyTwoWeek'))
        outstanding, preferred = self._split(self._price('sharesOutstanding'))
        floating, floating_rate = self._split(self._price('sharesFloating'))

        data = Series(data=dict(
            numbersDate=self.date,
            close=close,
            fiftyTwoWeekHigh=high,
            fiftyTwoWeekLow=low,
            foreignRate=self._price('foreignRate'),
            beta=self._price('beta'),
            sharesOutstanding=outstanding,
            sharesPreferred=preferred,
            sharesFloating=floating,
            sharesFloatingRate=floating_rate,
            ifrsType=self.gb if not self.ticker in SCHEMA.NUMBER_EXCEPTION else np.nan,
            fiscalPe=self._relative('fiscalPe'),
            forwardPe=self._relative('forwardPe'),
            industryPe=self._relative('industryPe'),
            fiscalPriceToBook=self._relative('fiscalPriceToBook'),
        ))
        data = data.map(self._typecast)

        if data.fiscalPe > 0:
            data['fiscalEps'] = round(data.close / data.fiscalPe, 2)
        data['forwardEps'] = round(data.close / data.forwardPe, 2) if data.forwardPe > 0 else np.nan
        try:
            data = pd.concat([data, self.estimation])
        except (ValueError, IndexError, KeyError):
            pass  # 컨센서스 테이블이 없는 종목
        return data

    @cached_property
    def numbers(self) -> Series:
        """스냅샷 지표 + 컨센서스 + 재무제표 파생 지표.

        재무제표 병합 단계만 분리해, 재무제표 미제공(ValueError) 종목에서도
        이미 파싱한 스냅샷 값(종가·52주 고저·PER·PBR·유동주식 등)을 버리지 않는다.
        """
        data = self.numbers_snapshot.copy()
        if not self.ticker in SCHEMA.NUMBER_EXCEPTION:
            try:
                data = pd.concat([
                    data,
                    self._statement2numbers(self.annual_statement, self.quarter_statement)
                ])
            except (ValueError, IndexError, KeyError) as e:
                # ValueError: 'No financial statement' (재무제표 미제공)
                data = self.numbers_snapshot.copy()
        data.name = self.ticker
        if not data.index.is_unique:
            data = data.sort_values(na_position='last') \
                .groupby(level=0) \
                .head(1)
        return data

    def _statement2numbers(self, yy: DataFrame, qq: DataFrame) -> Series:

        def __growth(arr: np.ndarray):
            if abs(arr[0]) <= 0.1:
                return np.nan
            if arr[0] < 0 < arr[-1]:
                return 9999.9999  # 흑자 전환
            if arr[0] > 0 > arr[-1]:
                return -9999.9999  # 적자 전환
            if arr[0] < 0 and arr[-1] < 0:
                return -9999.9998  # 적자 지속
            return round(100 * (arr[-1] - arr[0]) / abs(arr[0]), 2)

        def __payout_ratio(arr: np.ndarray):
            shares, dps, net_profit = arr
            if net_profit <= 0:
                return np.nan
            return round(100 * (1000 * shares) * dps / (net_profit * 1e+8), 2)

        # 확정 실적과 추정/잠정 실적 분리
        confirmed_yy, estimated_yy = self._separate_confirmed_estimated(yy)
        confirmed_qq, _ = self._separate_confirmed_estimated(qq)
        trailing = confirmed_qq.iloc[-4:].sum()

        # 매출처 이름
        sales_col = confirmed_yy.columns[0]
        fiscal_month = confirmed_yy.index[-1]

        # 영업이익률 계산 일원화
        confirmed_yy['영업이익률'] = round(100 * confirmed_yy['영업이익'] / confirmed_yy[sales_col], 2)
        confirmed_qq['영업이익률'] = round(100 * confirmed_qq['영업이익'] / confirmed_qq[sales_col], 2)
        estimated_yy['영업이익률'] = round(100 * estimated_yy['영업이익'] / estimated_yy[sales_col], 2)

        # 계산용 데이터
        # - 정적 데이터: 확정/잠정 실적 + 추정 실적 1개년
        # - 동적 데이터: 확정/잠정 실적 + 추정 실적 1개년에 대한 변화율
        columns = SCHEMA.KEY_CHANGE_RATE.copy()
        columns.update({sales_col: "revenue", "배당성향": "payoutRatio"})

        static = pd.concat([confirmed_yy, estimated_yy.iloc[[0]]])

        # 배당성향 계산
        # - 잠정 실적에 DPS가 존재하는 경우, 직전 확정 실적과 최근 4분기 합산 DPS 중 큰 값으로 대체
        if fiscal_month.endswith('(P)') and not pd.isna(static.at[fiscal_month, 'DPS']):
            static.at[fiscal_month, 'DPS'] \
                = max(static.at[confirmed_yy.index[-2], 'DPS'], trailing['DPS'])
        static['발행주식수'] = static['발행주식수'].ffill()
        static['배당성향'] = static[['발행주식수', 'DPS', '당기순이익']].apply(__payout_ratio, axis=1, raw=True)

        # 변화율(성장률) 계산
        # - 잠정 실적이 존재하는 경우, 결측치는 직전 확정실적으로 대체
        dynamic_fiscal = static[columns.keys()] \
            .rename(columns=columns) \
            .rolling(2) \
            .apply(__growth, raw=True) \
            .replace({9999.9999: "흑자전환", -9999.9999: "적자전환", -9999.9998: "적자지속"})
        if fiscal_month.endswith('(P)'):
            rebase = static.ffill().copy()
        else:
            rebase = static.copy()
        dynamic_estimated = rebase[columns.keys()] \
            .rename(columns=columns) \
            .rolling(2) \
            .apply(__growth, raw=True) \
            .replace({9999.9999: "흑자전환", -9999.9999: "적자전환", -9999.9998: "적자지속"})
        yoy = confirmed_qq[[c for c in columns if c in confirmed_qq.columns]] \
            .rename(columns=columns) \
            .rolling(5) \
            .apply(__growth, raw=True) \
            .replace({9999.9999: "흑자전환", -9999.9999: "적자전환", -9999.9998: "적자지속"}) \
            .iloc[-1][['revenue', 'profit', 'netProfit', 'profitRate', 'eps']]
        yoy.index = [f'yoy{col[0].upper()}{col[1:]}' for col in yoy.index]

        # 최근 4분기 합산 실적 및 최근 결산년도 주요 확정 실적 취합
        # - 최근 결산년도 EPS는 별도 계산
        # - 결측치는 직전 회계년도 실적으로 대체
        fiscal = static.loc[fiscal_month].copy()
        fiscal = fiscal.combine_first(static.loc[confirmed_yy.index[-2]])
        data = Series(data=dict(
            trailingRevenue=trailing[sales_col],
            trailingProfit=trailing['영업이익'],
            trailingNetProfit=trailing['당기순이익'],
            trailingProfitRate=100 * trailing['영업이익'] / trailing[sales_col] if trailing[sales_col] > 0 else np.nan,
            trailingEps=trailing['EPS'],
            fiscalMonth=fiscal.name,
            fiscalRevenue=fiscal[sales_col],
            fiscalProfit=fiscal['영업이익'],
            fiscalNetProfit=fiscal['당기순이익'],
            fiscalAsset=fiscal['자산총계'],
            fiscalCapital=fiscal['자본총계'],
            fiscalDebt=fiscal['부채총계'],
            fiscalDebtRatio=fiscal['부채비율'],
            fiscalRetentionRate=fiscal['유보율'],
            fiscalProfitRate=100 * fiscal['영업이익'] / fiscal[sales_col] if fiscal[sales_col] > 0 else np.nan,
            fiscalDps=fiscal['DPS'],
            # fiscalEps=fiscal['EPS'], # 직전 EPS 별도 계산 (중복 방지)
            fiscalDividendYield=fiscal['배당수익률'],
            fiscalPayoutRatio=fiscal['배당성향'],
            returnOnAsset=fiscal['ROA'],
            returnOnEquity=fiscal['ROE'],
        ))
        fiscal_pct = dynamic_fiscal.loc[fiscal_month]
        fiscal_pct = fiscal_pct.combine_first(dynamic_fiscal.loc[confirmed_yy.index[-2]])
        for col in columns.values():
            data[f'fiscal{col[0].upper() + col[1:]}Growth'] = fiscal_pct[col]
        for i, val in yoy.items():
            data[i] = val

        # 최근 추정년도 기준 실적
        data['estimatedMonth'] = est = estimated_yy.index[0]
        estimated = static.loc[est]
        for key, col in columns.items():
            if col == 'eps':
                continue  # @estimation과 중복 방지
            data[f'estimated{col[0].upper() + col[1:]}'] = estimated[key]

        estimated_pct = dynamic_estimated.loc[est]
        for col in columns.values():
            data[f'estimated{col[0].upper() + col[1:]}Growth'] = estimated_pct[col]

        return data


if __name__ == "__main__":
    fng = FnGuide('005930')
    # fng.annual_statement
    # fng.quarter_statement
    fng.quarter_statement_confirmed
    # fng.snapshot
    # fng.per_band
    # fng.foreign_rate
    # fng.products
    # fng.expenses
