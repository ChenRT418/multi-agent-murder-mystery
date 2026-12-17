"""ending 记录带 ending_key 回归测试（离线，不联网）。

验证：控制台路径 goto_next() 进入 end 阶段时，ending 消息的 data 里有 ending_key
（catch_killer/miss_killer），记录器不用再靠文本兜底识别。
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import script_db
from main import new_game_from_db

ok = total = 0


def check(name, cond, extra=""):
    global ok, total
    total += 1
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        print("FAIL ", name, extra)


_tmp = tempfile.mkdtemp(prefix="mm_endingkey_")
_dbpath = Path(_tmp) / "scripts.db"
shutil.copyfile("scripts.db", _dbpath)
db = script_db.ScriptDB(_dbpath)

# 《示例剧本 D》票型：角色04×3 / 角色06×2 -> catch_killer
msgs = []
game = new_game_from_db(db, "ju", out=msgs.append)
game.ws.votes = {"gu_dong": "liang_zhi", "lu_yu": "liang_zhi",
                 "song_liaoran": "liang_zhi", "ji_chunyan": "gu_dong",
                 "liang_zhi": "gu_dong"}
game.ws.phase = "vote"
game.goto_next()
end_msgs = [m for m in msgs if m.get("kind") == "ending"]
check("E1 goto_next 进入 end 阶段", game.ws.phase == "end", game.ws.phase)
check("E2 发出 ending 消息", len(end_msgs) == 1, len(end_msgs))
check("E3 ending data 带 ending_key=catch_killer",
      end_msgs and (end_msgs[0].get("data") or {}).get("ending_key") == "catch_killer",
      end_msgs[0].get("data") if end_msgs else None)

# 《示例剧本 C》票型：右卫门×3 / 角色15×2 -> miss_killer
msgs2 = []
game2 = new_game_from_db(db, "sample-c", out=msgs2.append)
game2.ws.votes = {"fang_ren": "you_wei_men", "zhi_hu": "you_wei_men",
                  "zheng_ze": "you_wei_men", "you_wei_men": "fang_ren",
                  "lei_yin": "fang_ren"}
game2.ws.phase = "vote"
game2.goto_next()
end_msgs2 = [m for m in msgs2 if m.get("kind") == "ending"]
check("E4 miss_killer 的 ending_key",
      end_msgs2 and (end_msgs2[0].get("data") or {}).get("ending_key") == "miss_killer",
      end_msgs2[0].get("data") if end_msgs2 else None)

print(f"\n{ok}/{total} passed")
sys.exit(0 if ok == total else 1)
