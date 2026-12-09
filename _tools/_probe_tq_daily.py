"""探：天勤日线序列的实际形状（datetime 单位 / 顺序 / 是否已填满）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime

from tqsdk import TqApi, TqAuth

from ttrade.tqsdk_symbols import read_account

user, pwd = read_account()
api = TqApi(auth=TqAuth(user, pwd), web_gui=False)
try:
    ser = api.get_kline_serial("SHFE.ag2702", 24 * 60 * 60, data_length=5)
    for _ in range(10):
        api.wait_update()
        if len(ser) and ser.iloc[-1]["close"] == ser.iloc[-1]["close"]:
            break
    print(ser[["datetime", "close"]].to_string())
    for i in range(len(ser)):
        ts = ser.iloc[i]["datetime"]
        try:
            d = datetime.fromtimestamp(float(ts) / 1e9)
        except Exception as exc:
            d = exc
        print(i, ts, d)
finally:
    api.close()
