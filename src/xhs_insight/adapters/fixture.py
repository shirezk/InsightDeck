"""演示数据源：生成确定性的合成笔记与评论，仅用于演示模式与测试。

所有数据均为合成样例，不来自真实平台；来源标识固定为 demo_xhs。
"""

from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta
from typing import Any

from ..models import PLATFORM_LABELS, Comment, HealthStatus, Note, SourceCapability
from ..pipeline.normalize import Normalizer
from ..resilience.clock import Clock
from ..utils import to_iso
from .base import AdapterFetchStats

PET_HINTS = ("宠物", "狗", "猫", "毛孩子", "铲屎", "汪星人", "喵星人")


def _pet_categories() -> list[dict[str, Any]]:
    return [
        {
            "key": "transport_rules",
            "title": "带宠乘车的规则不透明，常被拒载",
            "persona": "没有车的年轻宠物主",
            "scenario": "节假日带猫狗跨城或去郊区",
            "complaint": "网约车和高铁对宠物的规定不统一，临时容易被拒载",
            "alternative": "反复问司机、碰运气",
            "willingness": "strong",
            "intensity": 4,
            "gap": 4,
            "triggers": ["拒载", "不让上车", "高铁", "车厢", "网约车", "司机", "规定"],
            "comments": [
                "带狗打车被拒载了三次，最后只能加价叫宠物专车，规则一点都不透明。",
                "高铁到底能不能带猫？查了半天说法都不一样，到了车站还是不让进。",
                "网约车司机看到航空箱直接取消订单，带着猫在路边站了四十分钟。",
                "宠物能坐什么车全靠运气，平台规则写得含糊，司机说不拉就不拉。",
                "上次带猫坐顺风车，司机临时加价说宠物要另外算，真的很无语。",
            ],
        },
        {
            "key": "price",
            "title": "宠物托运价格不透明，报价差得离谱",
            "persona": "需要跨城托运的宠物主",
            "scenario": "春节回老家或跨省搬家",
            "complaint": "托运费从三百到一千多都有，中介不说明费用包含什么",
            "alternative": "问朋友、找中介、刷零散笔记",
            "willingness": "strong",
            "intensity": 4,
            "gap": 5,
            "triggers": ["托运", "八百", "价格", "报价", "中介", "收费", "多少钱"],
            "comments": [
                "宠物托运报价从三百到一千二都有，问了三家中介没说清到底包含什么。",
                "找中介托运花了八百，全程看不到宠物，只有到站发了一张照片。",
                "空运宠物要算笼子尺寸和检疫费，提前一周问价还在临时加钱。",
                "同样是跨省托运，朋友花五百我花一千，价格完全没有参考。",
                "托运公司说要加急费、保价费，算下来比我的机票还贵。",
            ],
        },
        {
            "key": "car_sickness",
            "title": "宠物晕车应激，喂药难又怕出事",
            "persona": "第一次带宠长途出行的新手主人",
            "scenario": "自驾回家或长途搬家",
            "complaint": "晕车药喂不进去，宠物一路呕吐和叫唤",
            "alternative": "硬扛、少喂水、问群友",
            "willingness": "medium",
            "intensity": 5,
            "gap": 4,
            "triggers": ["晕车", "晕车药", "喂药", "吐", "应激", "叫一路"],
            "comments": [
                "晕车药根本喂不进去，掰开嘴塞还被咬了一口，一路吐了三次。",
                "猫在车里应激一直叫，抓得航空箱都是毛，心疼又不知道怎么办。",
                "网上说提前喂晕车药，结果剂量也查不到，不敢乱喂。",
                "开了四个小时车，狗吐完就开始发抖，感觉再也不想带它出门了。",
                "宠物晕车只能硬扛，问了好几个群友也没个靠谱的办法。",
            ],
        },
        {
            "key": "hotel",
            "title": "宠物友好酒店难找，还到处加收清洁费",
            "persona": "想带宠出游的年轻情侣",
            "scenario": "周末周边游或跨城住宿",
            "complaint": "写着宠物友好到店却加价，或临时不让入住",
            "alternative": "逐个打电话确认、碰运气",
            "willingness": "medium",
            "intensity": 3,
            "gap": 4,
            "triggers": ["酒店", "民宿", "宠物友好", "清洁费", "押金", "入住"],
            "comments": [
                "订的时候写着宠物友好，到店又说大狗不能入住，只能临时换酒店。",
                "宠物友好民宿要额外收两百清洁费和五百押金，提前根本没写清楚。",
                "带猫找酒店太难了，打电话问了六家才有一家愿意接。",
                "酒店说可以带宠物，结果只能待在笼子里不能出房间，体验很差。",
                "每次订民宿都要反复确认能不能带狗，一个小红书攻略全靠自己整理。",
            ],
        },
        {
            "key": "gear",
            "title": "出行装备选择困难，买错还要重买",
            "persona": "第一次买宠物出行装备的主人",
            "scenario": "准备航空箱、背包或安全座椅",
            "complaint": "尺寸和安全性看不懂，推荐大多是广告",
            "alternative": "看测评、问客服、跟风买",
            "willingness": "medium",
            "intensity": 3,
            "gap": 3,
            "triggers": ["航空箱", "背包", "牵引绳", "安全座椅", "尺寸", "装备"],
            "comments": [
                "买了个网红宠物背包，装进去猫连转身都做不到，只能又买一个。",
                "航空箱尺寸到底要看哪些参数？问客服也说不清楚，买了才发现不能上飞机。",
                "宠物安全座椅五花八门，测评全是广告，根本不知道信谁。",
                "牵引绳买错卡扣，出门差点挣脱，新手真的不知道该买哪种。",
            ],
        },
        {
            "key": "documents",
            "title": "出行证件和检疫流程太折腾",
            "persona": "要带宠跨省或坐飞机的铲屎官",
            "scenario": "出发前办理免疫与检疫证明",
            "complaint": "不知道去哪办、要提前多久、材料经常缺",
            "alternative": "跑线下窗口、问宠物店",
            "willingness": "medium",
            "intensity": 3,
            "gap": 3,
            "triggers": ["检疫", "免疫", "证件", "疫苗", "盖章", "证明"],
            "comments": [
                "办个动物检疫证明跑了三个地方，第一次去还说少了一张免疫记录。",
                "宠物出行要准备哪些证件完全没谱，官方说明写得太分散。",
                "起飞前一天才发现检疫证明过期了，只能改签多花了好几百。",
                "宠物店说能代办证件，收两百块也不知道合不合规。",
            ],
        },
        {
            "key": "solo",
            "title": "一个人带宠长途太累，缺少可靠帮手",
            "persona": "独自带宠搬家的打工人",
            "scenario": "跨城搬家或独自返乡",
            "complaint": "行李加宠物忙不过来，托运又不放心",
            "alternative": "麻烦朋友、找跑腿、自己硬扛",
            "willingness": "weak",
            "intensity": 3,
            "gap": 3,
            "triggers": ["一个人", "搬不动", "寄养", "接送", "帮忙", "独自"],
            "comments": [
                "一个人带猫搬家，左手猫包右手行李箱，过安检的时候真的崩溃。",
                "寄养一周回来狗瘦了一圈，以后再也不敢随便找寄养。",
                "有没有靠谱的宠物接送服务？一个人真的搬不动笼子和行李。",
                "带狗回老家要转两趟车，中间还要找地方让它上厕所，太累了。",
            ],
        },
        {
            "key": "insurance",
            "title": "出行意外缺保障，出事不知道找谁",
            "persona": "担心宠物出行安全的谨慎主人",
            "scenario": "托运、乘车或寄养途中出现意外",
            "complaint": "普通宠物保险不保出行，托运出问题责任难界定",
            "alternative": "签简单协议、自认倒霉",
            "willingness": "weak",
            "intensity": 2,
            "gap": 5,
            "triggers": ["保险", "受伤", "丢失", "惊吓", "出事", "责任"],
            "comments": [
                "托运前问有没有保险，对方说丢了按运费赔，连狗的价值都不够。",
                "宠物出行出了意外到底谁负责？托运协议里全是免责条款。",
                "想给狗买份出行保险，看了几家都不保托运途中，只能作罢。",
                "朋友家猫托运回来应激住院，最后也没谈出个赔偿方案。",
            ],
        },
    ]


def _generic_categories() -> list[dict[str, Any]]:
    return [
        {
            "key": "price",
            "title": "价格不透明，报价差别大",
            "persona": "对价格敏感的用户",
            "scenario": "购买前比价",
            "complaint": "同类服务报价差异大，费用明细说不清",
            "alternative": "问朋友、看零散笔记",
            "willingness": "medium",
            "intensity": 4,
            "gap": 4,
            "triggers": ["价格", "多少钱", "报价", "贵", "收费", "性价比"],
            "comments": [
                "做了半天{kw}的功课，问了三家报价差了一倍，没有一家说得清包含什么。",
                "{kw}的收费项目太多了，基础价看着便宜，加上各种费用完全超出预算。",
                "同样是{kw}，朋友花的钱只有我的一半，价格一点参考都没有。",
                "网上说{kw}很便宜，实际去问才发现到处都要加钱。",
            ],
        },
        {
            "key": "info",
            "title": "信息分散，缺少可靠对比",
            "persona": "第一次接触该领域的普通用户",
            "scenario": "做决定前搜集资料",
            "complaint": "信息散落在各处，说法互相矛盾",
            "alternative": "刷笔记、问朋友、凭感觉选",
            "willingness": "weak",
            "intensity": 3,
            "gap": 4,
            "triggers": ["攻略", "对比", "搜不到", "信息", "不知道", "测评"],
            "comments": [
                "做{kw}功课做了好几天，信息越看越乱，不知道到底该信谁。",
                "想找一份靠谱的{kw}对比，结果全是广告和软文，看不到真实体验。",
                "关于{kw}的攻略太散了，收藏了几十篇还是不知道怎么开始。",
                "每个人的说法都不一样，{kw}这个东西真的缺少一份能直接参考的指南。",
            ],
        },
        {
            "key": "newbie",
            "title": "新手缺入门指引，容易踩坑",
            "persona": "第一次尝试的新手",
            "scenario": "第一次接触并下单",
            "complaint": "流程和注意事项没人讲清楚，第一次就踩坑",
            "alternative": "边做边问、看零散经验贴",
            "willingness": "medium",
            "intensity": 3,
            "gap": 3,
            "triggers": ["新手", "第一次", "踩坑", "不会", "小白"],
            "comments": [
                "第一次做{kw}完全不知道从哪下手，问了好几个人说法都不一样。",
                "新手做{kw}真的很容易踩坑，我当时要是有人提醒就好了。",
                "网上教程都默认你懂，第一次做{kw}的人根本看不懂。",
                "小白求问{kw}要准备什么，搜了一圈全是模棱两可的答案。",
            ],
        },
        {
            "key": "aftersales",
            "title": "售后响应慢，退换麻烦",
            "persona": "已经付费的用户",
            "scenario": "服务出问题需要售后",
            "complaint": "客服推诿、回复慢，退款流程复杂",
            "alternative": "反复催、自己吃哑巴亏",
            "willingness": "weak",
            "intensity": 3,
            "gap": 3,
            "triggers": ["售后", "客服", "退款", "退换", "不理"],
            "comments": [
                "出了问题找{kw}的客服，消息发了一天都没人回，售后太慢了。",
                "申请{kw}退款要填一堆材料，拖了半个月还没到账。",
                "售前秒回，出问题之后客服就开始已读不回，{kw}的售后真的让人失望。",
                "本来想退换，结果被各种理由推来推去，最后只能算了。",
            ],
        },
        {
            "key": "hidden_fee",
            "title": "隐形收费多，到店临时加价",
            "persona": "预算有限的用户",
            "scenario": "到店或交付时结算",
            "complaint": "下单时不说清楚，到了现场不断加钱",
            "alternative": "当场交涉、无奈接受",
            "willingness": "weak",
            "intensity": 4,
            "gap": 4,
            "triggers": ["隐形", "加价", "额外", "押金", "乱收费"],
            "comments": [
                "下单的时候说好一口价，到了现场又收什么材料费和服务费，隐形收费太多了。",
                "做{kw}之前完全没想到还有押金和清洁费，临时加价让人很不舒服。",
                "页面上的价格看着便宜，结算时多出来好几百的额外费用。",
                "每次做{kw}都要提防各种加价，体验真的很差。",
            ],
        },
        {
            "key": "choice",
            "title": "选择困难，不知道如何挑选",
            "persona": "面对多个选项的纠结用户",
            "scenario": "在多个商家或方案之间做选择",
            "complaint": "选项太多、差异说不清，很难判断哪个适合自己",
            "alternative": "看销量、问客服、随便选",
            "willingness": "weak",
            "intensity": 3,
            "gap": 3,
            "triggers": ["选择", "纠结", "哪家", "哪个", "怎么选"],
            "comments": [
                "为了选{kw}的方案看了十几个，越看越纠结，不知道哪个适合自己。",
                "各家都说自己好，{kw}到底怎么选没人讲清楚。",
                "选{kw}选到失眠，参数看得懂但不知道哪个更重要。",
                "最后凭感觉选了一个，结果发现并不适合自己。",
            ],
        },
        {
            "key": "time",
            "title": "流程耗时，等待时间长",
            "persona": "工作繁忙的用户",
            "scenario": "预约、排队或等待交付",
            "complaint": "等待时间超出预期，流程效率低",
            "alternative": "反复催进度、请假去处理",
            "willingness": "weak",
            "intensity": 3,
            "gap": 2,
            "triggers": ["排队", "等待", "耗时", "太久", "效率"],
            "comments": [
                "为了做{kw}请了半天假，排队等了两个多小时，太耗时间了。",
                "{kw}的流程比想象中慢很多，中间还要反复跑好几次。",
                "客服说当天能弄好，结果等了三天，时间成本真的很高。",
                "每次处理{kw}的事情都要等很久，效率低得离谱。",
            ],
        },
        {
            "key": "trust",
            "title": "缺乏真实评价，害怕被坑",
            "persona": "谨慎决策的用户",
            "scenario": "挑选前查看评价与避雷",
            "complaint": "真实评价太少，分不清广告和水军",
            "alternative": "翻评论区、问熟人",
            "willingness": "weak",
            "intensity": 3,
            "gap": 4,
            "triggers": ["真实", "评价", "避雷", "翻车", "被坑"],
            "comments": [
                "看{kw}的评价全是好评，真去体验才发现完全不是那么回事。",
                "想找点真实的{kw}避雷经验，结果清一色都是推广。",
                "评论区看着差不多，分不清哪些是真实用户，最后还是被坑了。",
                "做{kw}最怕的就是翻车，偏偏网上找不到几句实话。",
            ],
        },
    ]


NOISE_COMMENTS = ["互粉互关", "打卡", "111", "来啦来啦", "dddd"]
COMMENT_PREFIXES = [
    "说实话，",
    "讲真，",
    "亲身经历，",
    "身边朋友也遇到过，",
    "我那次真的，",
    "不得不说，",
]
COMMENT_TAILS = [
    "真的踩坑了。",
    "有没有靠谱的解决办法？",
    "希望有人整理一份避坑攻略。",
    "这次真的长教训了。",
    "大家有类似经历吗？",
    "求有经验的朋友支个招。",
    "感觉不是我一个人遇到。",
    "下次一定提前做功课。",
    "说出来给后来人提个醒。",
    "现在想想还是很崩溃。",
]


class DemoFixtureAdapter:
    """合成样例数据源；确定性生成，无网络访问。"""

    def __init__(
        self,
        source_id: str,
        normalizer: Normalizer,
        clock: Clock,
        platform: str = "xiaohongshu",
    ) -> None:
        self.source_id = source_id
        self.platform = platform
        self.normalizer = normalizer
        self.clock = clock
        self.stats = AdapterFetchStats()
        self.capability = SourceCapability(
            transport="fixture",
            platform=platform,
            content_types=["note"],
            max_comments_per_note_hint=12,
            supports_pagination=False,
            requires_transient_handle=False,
            auth_mode="none",
        )
        self._comments_by_note: dict[str, list[Comment]] = {}

    async def health_check(self) -> HealthStatus:
        return HealthStatus(status="ok", detail="演示数据源（合成样例）")

    def _generate(self, keyword: str) -> tuple[list[Note], dict[str, list[Comment]]]:
        seed = int.from_bytes(hashlib.sha256(keyword.encode("utf-8")).digest()[:8], "big")
        rng = random.Random(seed)
        now = self.clock.now()
        kw = keyword.strip()
        lowered = kw.lower()
        is_pet = any(hint in lowered for hint in PET_HINTS)
        categories = _pet_categories() if is_pet else _generic_categories()
        notes: list[Note] = []
        comments_map: dict[str, list[Comment]] = {}
        authors = ["豆豆妈", "阿柴同学", "团子爸", "一只橘", "小满", "路过的铲屎官", "山野慢慢"]
        collected_at = to_iso(now)

        note_total = 14
        for i in range(note_total):
            cat_a = categories[i % len(categories)]
            cat_b = categories[(i + 3) % len(categories)]
            note_id = f"demo_note_{i + 1:02d}"
            published = now - timedelta(days=rng.randint(2, 40), hours=rng.randint(0, 20))
            if is_pet:
                title = f"带宠出行实测｜{cat_a['title']}，踩过的坑都整理在这了"
                content = (
                    f"这次带毛孩子出门，最深的感受就是：{cat_a['complaint']}。"
                    f"{cat_b['complaint']}，前前后后问了好几家、翻了很多笔记，还是踩了坑。"
                    f"把经历整理出来，给同样要带宠物出行的朋友一点参考，希望少走点弯路。"
                    f"尤其是{cat_a['scenario']}的时候，{cat_a['title']}这件事一定要提前做功课。"
                )
            else:
                title = f"{kw}体验记录｜{cat_a['title']}，真实经历分享"
                content = (
                    f"最近因为{kw}的事情做了不少功课，最大的感受是{cat_a['complaint']}。"
                    f"{cat_b['complaint']}，问了几家、看了很多笔记，最后还是踩了坑。"
                    f"把过程记录下来，给同样在了解{kw}的朋友一点参考，"
                    f"尤其是遇到{cat_a['scenario']}的情况，{cat_a['title']}真的很容易被忽略。"
                )
            # 非小红书演示平台加平台前缀，模拟不同平台内容差异，避免跨平台去重误伤样例数据
            if self.platform != "xiaohongshu":
                prefix = f"【{PLATFORM_LABELS.get(self.platform, self.platform)}】"
                title = f"{prefix}{title}"
                content = f"{prefix}{content}"
            note = self.normalizer.finalize_note(
                source=self.source_id,
                platform=self.platform,
                note_id=note_id,
                title=title,
                content=content,
                author=authors[i % len(authors)],
                published_at=to_iso(published),
                liked=rng.randint(80, 980),
                collected=rng.randint(20, 420),
                commented=rng.randint(12, 90),
                collected_at=collected_at,
            )
            if note is None:
                continue
            notes.append(note)

            n_comments = 9 if i % 2 == 0 else 8
            per_note: list[Comment] = []
            for j in range(n_comments):
                cat = cat_a if j % 2 == 0 else cat_b
                template = cat["comments"][(i + j // 2) % len(cat["comments"])]
                base_text = template.format(kw=kw) if "{kw}" in template else template
                tail = COMMENT_TAILS[(i * 3 + j * 5) % len(COMMENT_TAILS)]
                prefix = COMMENT_PREFIXES[(i + j * 2) % len(COMMENT_PREFIXES)]
                content_text = f"{prefix}{base_text}{tail}"
                created = min(
                    now,
                    published + timedelta(days=rng.randint(0, 3), hours=rng.randint(1, 10)),
                )
                is_noise_slot = i % 5 == 4 and j == n_comments - 1
                is_dup_slot = i in (2, 9) and j == 5
                if is_noise_slot:
                    content_text = NOISE_COMMENTS[(i // 5) % len(NOISE_COMMENTS)]
                elif is_dup_slot:
                    dup_cat = categories[0]
                    dup_base = (
                        dup_cat["comments"][0].format(kw=kw)
                        if "{kw}" in dup_cat["comments"][0]
                        else dup_cat["comments"][0]
                    )
                    content_text = f"{COMMENT_PREFIXES[0]}{dup_base}{COMMENT_TAILS[0]}"
                comment = self.normalizer.finalize_comment(
                    source=self.source_id,
                    platform=self.platform,
                    note_id=note_id,
                    comment_id=f"demo_c_{i + 1:02d}_{j + 1:02d}",
                    content=content_text,
                    like_count=rng.randint(0, 320),
                    created_at=to_iso(created),
                    author=authors[(i + j) % len(authors)],
                    collected_at=collected_at,
                )
                if comment is not None:
                    per_note.append(comment)
            comments_map[note_id] = per_note
        return notes, comments_map

    async def search_notes(self, keyword: str, limit: int) -> list[Note]:
        notes, comments_map = self._generate(keyword)
        self._comments_by_note = comments_map
        self.stats = AdapterFetchStats()
        self.stats.raw_notes = len(notes)
        return notes[: max(0, limit)]

    async def get_comments(self, note_id: str, limit: int) -> list[Comment]:
        comments = self._comments_by_note.get(note_id, [])
        self.stats.raw_comments += len(comments)
        return comments[: max(0, limit)]

    async def close(self) -> None:
        self._comments_by_note.clear()
