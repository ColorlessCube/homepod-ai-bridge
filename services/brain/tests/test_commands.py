"""一句话会不会动到设备。误执行的代价大（猫被多喂、灯在错的时候开关）又不易发现，新说法加在这两张表里。"""

import pytest
from conftest import ROOT

from homepod_brain.config import load_config
from homepod_brain.intent import RuleClassifier

EXECUTES = {
    "打开厨房灯": ["kitchen_light/turn_on"],
    "把书房的灯关掉。": ["study_light/turn_off"],
    "帮我把厨房灯关一下": ["kitchen_light/turn_off"],
    "可以帮我开一下书房灯吗？": ["study_light/turn_on"],
    "厨房灯和书房灯都打开": ["kitchen_light/turn_on", "study_light/turn_on"],
    "打开厨房灯、书房灯": ["kitchen_light/turn_on", "study_light/turn_on"],
    "打开厨房灯，关掉书房灯。": ["kitchen_light/turn_on", "study_light/turn_off"],
    "厨房灯坏了，打开书房灯": ["study_light/turn_on"],
    "打开厨房灯，看看喂食器": ["kitchen_light/turn_on"],
    "把书房灯的开关打开": ["study_light/turn_on"],
    "打开 study light": ["study_light/turn_on"],
    "Turn off the kitchen light, please.": ["kitchen_light/turn_off"],
    "打开喂食器": ["pet_feeder/feed"],
    "打开喂食器，给小猫喂点猫粮": ["pet_feeder/feed"],
    "给小猫喂点猫粮": ["pet_feeder/feed"],
    "喂一点猫粮": ["pet_feeder/feed"],
    "加点猫粮吧": ["pet_feeder/feed"],
    "帮我喂一下小猫": ["pet_feeder/feed"],
    "喂猫": ["pet_feeder/feed"],
    "能不能给猫喂点吃的？": ["pet_feeder/feed"],
    "不好意思，把书房灯打开好吗？谢谢": ["study_light/turn_on"],
    "打开书房灯，然后打开喂食器": ["study_light/turn_on", "pet_feeder/feed"],
    # 微信云端和离线识别对“给小猫喂点猫粮”“打开喂食器”的真实误听
    # 微信离线对书房真人录音的误听
}

LEAVES_DEVICES_ALONE = [
    # 否定与取消
    "不要打开书房灯",
    "别喂猫",
    "不喂猫了",
    "取消喂猫",
    "先别关书房灯",
    "打开书房灯，算了不用了",
    # 提问
    "书房灯开着吗",
    "喂过猫了吗",
    "喂猫了没",
    "喂猫？",
    "可以喂猫粮了吗",
    "怎么打开书房灯",
    # 已经发生
    "刚才给小猫喂猫粮了",
    "我刚喂猫了",
    "喂猫了",
    "打开了喂食器",
    # 延时或有条件
    "10分钟后关掉厨房灯",
    "明天早上七点打开书房灯",
    "七点喂猫",
    "8点喂猫",
    "十一点关书房灯",
    "晚点喂猫",
    "七点关书房灯",
    "等会儿打开书房灯",
    "提醒我关厨房灯",
    "记得喂猫",
    "如果下雨就关掉书房灯",
    # 说的是别的事
    "给猫喂药",
    "能给猫喂牛奶吗",
    "打开猫粮袋",
    "打开喂食器的盖子",
    "猫粮喂多了",
    "猫粮没了",
    "把猫粮加到购物清单",
    "给宝宝喂奶",
    "喂",
    "关于书房灯的历史",
    "打开客厅灯",
    "打开除房。",
    # 做不到或互相矛盾
    "关闭喂食器",
    "打开书房灯再关掉书房灯",
    "打开书房灯，关掉书房灯",
]


from conftest import TEST_CONFIG

@pytest.fixture
def classify():
    config = load_config(TEST_CONFIG)
    return RuleClassifier(config.classifier, config.devices, config.classifier.rules, has_jev=False).classify


@pytest.mark.parametrize(("text", "expected"), EXECUTES.items())
def test_executes(classify, text, expected):
    assert [f"{c.device_id}/{c.action}" for c in classify(text).commands] == expected


@pytest.mark.parametrize("text", LEAVES_DEVICES_ALONE)
def test_leaves_devices_alone(classify, text):
    assert classify(text).commands == ()
