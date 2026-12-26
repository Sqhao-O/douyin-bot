#!/usr/bin/env python3
"""Offline unit tests for douyin_browse.py (feed/hotboard/profile/search/notifications/follow/engage)."""
import argparse
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import douyin_actions as da
import douyin_browse as dbrowse
import douyin_cdp as cdpmod


class TestDouyinBrowsePure(unittest.TestCase):
    def test_normalize_profile_url(self):
        self.assertEqual(dbrowse.normalize_profile_url("self"), "https://www.douyin.com/user/self")
        self.assertEqual(dbrowse.normalize_profile_url("MS4wLjAB_abc"), "https://www.douyin.com/user/MS4wLjAB_abc")
        self.assertEqual(dbrowse.normalize_profile_url("/user/self"), "https://www.douyin.com/user/self")
        with self.assertRaises(ValueError):
            dbrowse.normalize_profile_url("https://www.douyin.com/chat")

    def test_normalize_follow_target(self):
        url, uid = dbrowse.normalize_follow_target("MS4wLjABAAAA_test_creator_01")
        self.assertEqual(url, "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_01")
        self.assertEqual(uid, "MS4wLjABAAAA_test_creator_01")

        url2, uid2 = dbrowse.normalize_follow_target(
            "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_02?from_tab_name=main"
        )
        self.assertEqual(url2, "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_02")
        self.assertEqual(uid2, "MS4wLjABAAAA_test_creator_02")

        url3, uid3 = dbrowse.normalize_follow_target("/user/MS4wLjABAAAA_test_creator_03")
        self.assertEqual(url3, "https://www.douyin.com/user/MS4wLjABAAAA_test_creator_03")
        self.assertEqual(uid3, "MS4wLjABAAAA_test_creator_03")

        for bad in (
            "", "self", "/user/self", "https://www.douyin.com/user/self",
            "https://www.douyin.com/chat", "https://example.com/user/abc123456",
            "https://www.douyin.com/video/7000000000000000001", "short",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                dbrowse.normalize_follow_target(bad)

    def test_extract_works_from_post_and_search_payloads_enriched(self):
        post_pl = [{
            "aweme_list": [
                {
                    "aweme_id": "7000000000000000001",
                    "aweme_type": 0,
                    "desc": "示例博主B测试视频",
                    "is_top": True,
                    "user_digged": 1,
                    "collect_stat": 0,
                    "author": {
                        "nickname": "测试作者",
                        "sec_uid": "MS4wLjABAAAA_author_01",
                        "unique_id": "creator_demo_01",
                    },
                    "statistics": {"digg_count": 11000, "comment_count": 236, "collect_count": 1500},
                },
                {
                    "aweme_id": "7000000000000000002",
                    "aweme_type": 68,
                    "desc": "示例图文",
                    "images": [{"uri": "a"}],
                    "author": {"nickname": "示例博主A"},
                    "statistics": {"digg_count": 500},
                },
            ]
        }]
        works = dbrowse.extract_works_from_post_payloads(post_pl, limit=5)
        self.assertEqual(len(works), 2)
        self.assertEqual(works[0]["type"], "video")
        self.assertEqual(works[0]["author_sec_uid"], "MS4wLjABAAAA_author_01")
        self.assertEqual(works[0]["author_unique_id"], "creator_demo_01")
        self.assertTrue(works[0]["is_top"])
        self.assertTrue(works[0]["is_liked"])
        self.assertFalse(works[0]["is_collected"])
        self.assertEqual(works[1]["type"], "note")
        self.assertEqual(works[1]["author_sec_uid"], "")
        self.assertEqual(works[1]["author_unique_id"], "")
        self.assertEqual(works[1]["url"], "https://www.douyin.com/note/7000000000000000002")

        search_pl = [{"data": [{"aweme_info": post_pl[0]["aweme_list"][0]}]}]
        sworks = dbrowse.extract_works_from_search_payloads(search_pl, limit=5)
        self.assertEqual(len(sworks), 1)
        self.assertEqual(sworks[0]["aweme_id"], "7000000000000000001")
        self.assertEqual(sworks[0]["author_sec_uid"], "MS4wLjABAAAA_author_01")
        self.assertEqual(sworks[0]["author_unique_id"], "creator_demo_01")

    def test_user_search_xhr_parsing_and_exact_match(self):
        payloads = [{
            "status_code": 0,
            "user_list": [
                {
                    "user_info": {
                        "nickname": "DemoCreatorAlpha",
                        "sec_uid": "MS4wLjABAAAA_user_001",
                        "unique_id": "Alpha_ID_88",
                        "short_id": "10088001",
                        "uid": "100000001",
                        "follower_count": 12500,
                        "total_favorited": 98765,
                        "secret": 0,
                        "signature": "分享编程与摄影",
                        "custom_verify": "优质科技创作者",
                        "follow_status": 1,
                        "follower_status": 1,
                    }
                },
                {
                    "user_info": {
                        "nickname": "DemoCreatorAlpha高仿号",
                        "sec_uid": "MS4wLjABAAAA_user_002",
                        "unique_id": "fake_alpha_99",
                        "short_id": "10088002",
                        "uid": "100000002",
                        "follower_count": 42,
                        "total_favorited": 100,
                        "secret": 1,
                        "signature": "",
                        "custom_verify": "",
                        "follow_status": 0,
                        "follower_status": 0,
                    }
                },
            ],
        }]

        # 1. Exact match by unique_id (case-insensitive) + total_favorited & is_private (Item 7)
        u_by_uid = dbrowse.extract_users_from_search_payloads(payloads, query="alpha_id_88", limit=10)
        self.assertEqual(len(u_by_uid), 2)
        self.assertTrue(u_by_uid[0]["exact_match"])
        self.assertEqual(u_by_uid[0]["exact_match_field"], "unique_id")
        self.assertEqual(u_by_uid[0]["total_favorited"], 98765)
        self.assertFalse(u_by_uid[0]["is_private"])
        self.assertEqual(u_by_uid[0]["follow_status"], 2)
        self.assertEqual(u_by_uid[0]["follow_label"], "互相关注")
        self.assertEqual(u_by_uid[0]["verified"], "优质科技创作者")
        self.assertEqual(u_by_uid[0]["profile_url"], "https://www.douyin.com/user/MS4wLjABAAAA_user_001")
        self.assertFalse(u_by_uid[1]["exact_match"])
        self.assertIsNone(u_by_uid[1]["exact_match_field"])
        self.assertEqual(u_by_uid[1]["total_favorited"], 100)
        self.assertTrue(u_by_uid[1]["is_private"])
        self.assertEqual(u_by_uid[1]["follow_status"], 0)

        # 2. Exact match by short_id
        u_by_sid = dbrowse.extract_users_from_search_payloads(payloads, query="10088002", limit=10)
        self.assertFalse(u_by_sid[0]["exact_match"])
        self.assertTrue(u_by_sid[1]["exact_match"])
        self.assertEqual(u_by_sid[1]["exact_match_field"], "short_id")

        # 3. Exact match by nickname (case-insensitive)
        u_by_nick = dbrowse.extract_users_from_search_payloads(payloads, query="democreatoralpha", limit=10)
        self.assertTrue(u_by_nick[0]["exact_match"])
        self.assertEqual(u_by_nick[0]["exact_match_field"], "nickname")
        self.assertFalse(u_by_nick[1]["exact_match"])

        # 4. Embedded user card inside general search data[]
        gen_payloads = [{
            "data": [
                {
                    "type": 4,
                    "user_list": [{
                        "user_info": {
                            "nickname": "嵌入式博主",
                            "sec_uid": "MS4wLjABAAAA_embed_01",
                            "unique_id": "embed_01",
                            "short_id": "20001",
                            "uid": "200001",
                            "follower_count": 999,
                            "follow_status": 1,
                            "follower_status": 0,
                        }
                    }],
                }
            ]
        }]
        matched = dbrowse.extract_users_from_search_payloads(gen_payloads, query="embed_01", limit=5)
        self.assertEqual(len(matched), 1)
        self.assertTrue(matched[0]["exact_match"])
        self.assertEqual(matched[0]["exact_match_field"], "unique_id")
        self.assertEqual(matched[0]["follow_status"], 1)
        self.assertEqual(matched[0]["follow_label"], "已关注")

    def test_rich_profile_parsing_and_private_tab_detection(self):
        prof_pl = [{
            "status_code": 0,
            "user": {
                "nickname": "创作者样例",
                "sec_uid": "MS4wLjABAAAA_prof_01",
                "unique_id": "sample_uid_01",
                "signature": "记录日常与技术",
                "ip_location": "IP属地：上海",
                "follower_count": 3200,
                "following_count": 128,
                "total_favorited": 45600,
                "aweme_count": 64,
                "follow_status": 1,
                "follower_status": 0,
                "show_favorite_list": False,
            },
        }]
        prof = dbrowse.parse_profile_detail(prof_pl, dom_profile={"nickname": "DOM回退名"}, is_self=False)
        self.assertEqual(prof["nickname"], "创作者样例")
        self.assertEqual(prof["sec_uid"], "MS4wLjABAAAA_prof_01")
        self.assertEqual(prof["unique_id"], "sample_uid_01")
        self.assertEqual(prof["ip_location"], "IP属地：上海")
        self.assertEqual(prof["follower_count"], 3200)
        self.assertEqual(prof["following_count"], 128)
        self.assertEqual(prof["total_favorited"], 45600)
        self.assertEqual(prof["aweme_count"], 64)
        self.assertEqual(prof["follow_status"], 1)
        self.assertEqual(prof["follow_label"], "已关注")

        # Self profile with public/private work counts (Item 8: aweme_count=5, top tab "作品 2" -> public=2, private=3)
        prof_self = dbrowse.parse_profile_detail(
            [{"user": {"nickname": "我的测试主页", "sec_uid": "MS4wLjAB_self", "aweme_count": 5}}],
            dom_profile={"nickname": "我的测试主页", "unique_id": "my_id", "public_aweme_count": 2},
            is_self=True,
        )
        self.assertEqual(prof_self["nickname"], "我的测试主页")
        self.assertEqual(prof_self["aweme_count"], 5)
        self.assertEqual(prof_self["public_aweme_count"], 2)
        self.assertEqual(prof_self["private_aweme_count"], 3)
        self.assertIsNone(prof_self["follow_status"])
        self.assertEqual(prof_self["follow_label"], "自己")
        self.assertEqual(dbrowse.compute_profile_work_counts(5, None), (None, None))
        self.assertEqual(dbrowse.compute_profile_work_counts(2, 5), (5, 0))

        # Private likes via profile show_favorite_list=False
        is_priv, msg = dbrowse.detect_private_tab("likes", [], profile_xhr_user=prof_pl[0]["user"])
        self.assertTrue(is_priv)
        self.assertIn("隐藏", msg)

        # Private likes via XHR status_code != 0
        is_priv2, msg2 = dbrowse.detect_private_tab("likes", [{"status_code": 2150, "status_msg": "喜欢列表仅自己可见"}])
        self.assertTrue(is_priv2)
        self.assertIn("仅自己可见", msg2)

        # Private favorites via DOM notice
        is_priv3, msg3 = dbrowse.detect_private_tab("favorites", [], dom_notice="由于该用户隐私设置，收藏内容不可见")
        self.assertTrue(is_priv3)
        self.assertIn("不可见", msg3)

        # Private likes via profile favorite_permission == 1 or tab lock icon (other user)
        is_priv_perm, _ = dbrowse.detect_private_tab("likes", [], profile_xhr_user={"favorite_permission": 1}, is_self=False)
        self.assertTrue(is_priv_perm)
        is_priv_lock, _ = dbrowse.detect_private_tab("likes", [], has_lock_icon=True, is_self=False)
        self.assertTrue(is_priv_lock)

        # Own profile (/user/self): lock icon + show_favorite_list=False MUST NOT be treated as private!
        is_self_priv, _ = dbrowse.detect_private_tab(
            "likes",
            [],
            profile_xhr_user={"show_favorite_list": False, "favorite_permission": 1},
            has_lock_icon=True,
            is_self=True,
        )
        self.assertFalse(is_self_priv)

        # Article type (aweme_type=163) parsed cleanly
        art = dbrowse.parse_aweme_item_dict({
            "aweme_id": "7000000000000000099",
            "aweme_type": 163,
            "desc": "长图文示例标题",
            "author": {"nickname": "专栏作者", "sec_uid": "MS4wLjAB_art_1", "unique_id": "art_uid"},
            "statistics": {"digg_count": 120},
        })
        self.assertEqual(art["type"], "article")
        self.assertEqual(art["url"], "https://www.douyin.com/article/7000000000000000099")

        # Public posts never marked private
        is_priv4, _ = dbrowse.detect_private_tab("posts", [], dom_notice="私密")
        self.assertFalse(is_priv4)

    def test_notifications_xhr_parsing_and_filtering(self):
        payloads = [{
            "status_code": 0,
            "total_unread": 3,
            "notice_list_v2": [
                {
                    "nid_str": "n_like_1",
                    "type": 41,
                    "create_time": 1700000100,
                    "has_read": False,
                    "digg": {
                        "from_user": [{"nickname": "粉丝甲", "sec_uid": "MS4wLjAB_f1", "unique_id": "fan_01"}],
                        "aweme": {"aweme_id": "7000000000000000001", "aweme_type": 0},
                        "content": "赞了你的作品",
                    },
                },
                {
                    "nid_str": "n_comment_1",
                    "type": 31,
                    "create_time": 1700000200,
                    "has_read": False,
                    "comment": {
                        "from_user": {"nickname": "粉丝乙", "sec_uid": "MS4wLjAB_f2", "unique_id": "fan_02"},
                        "comment": {"cid": "7000000000000000111", "text": "拍得太好了！", "aweme_id": "7000000000000000002"},
                        "aweme": {"aweme_id": "7000000000000000002", "aweme_type": 68, "images": [{"uri": "x"}]},
                    },
                },
                {
                    "nid_str": "n_at_1",
                    "type": 45,
                    "create_time": 1700000300,
                    "has_read": True,
                    "at": {
                        "from_user": {"nickname": "粉丝丙", "sec_uid": "MS4wLjAB_f3", "unique_id": "fan_03"},
                        "content": "@你 一起来看",
                        "aweme": {"aweme_id": "7000000000000000003", "aweme_type": 0},
                        "cid": "7000000000000000222",
                    },
                },
                {
                    "nid_str": "n_follow_1",
                    "type": 33,
                    "create_time": 1700000400,
                    "has_read": False,
                    "follow": {
                        "from_user": {"nickname": "粉丝丁", "sec_uid": "MS4wLjAB_f4", "unique_id": "fan_04"},
                        "content": "关注了你",
                    },
                },
                # Duplicate notice_id should be deduped
                {
                    "nid_str": "n_follow_1",
                    "type": 33,
                    "create_time": 1700000400,
                    "has_read": False,
                    "follow": {
                        "from_user": {"nickname": "粉丝丁", "sec_uid": "MS4wLjAB_f4", "unique_id": "fan_04"},
                        "content": "关注了你",
                    },
                },
                # type=9009 interactive_notice (recommend)
                {
                    "nid_str": "n_rec_1",
                    "type": 9009,
                    "create_time": 1700000500,
                    "has_read": True,
                    "interactive_notice": {
                        "from_user": [{"nickname": "粉丝戊", "sec_uid": "MS4wLjAB_f5", "unique_id": "fan_05"}],
                        "aweme": {"aweme_id": "7000000000000000004", "aweme_type": 0},
                        "content": "",
                        "title": {"title": "推荐了你的作品"},
                    },
                },
            ],
        }]

        res_all = dbrowse.extract_notifications_from_payloads(payloads, category="all", limit=20)
        self.assertEqual(res_all["unread_count"], 3)
        self.assertEqual(len(res_all["items"]), 5)
        self.assertEqual(res_all["items"][-1]["type"], "other")
        self.assertEqual(res_all["items"][-1]["content"], "推荐了你的作品")

        res_comment = dbrowse.extract_notifications_from_payloads(payloads, category="comment", limit=20)
        self.assertEqual(len(res_comment["items"]), 1)
        c_item = res_comment["items"][0]
        self.assertEqual(c_item["type"], "comment")
        self.assertEqual(c_item["from_user"]["nickname"], "粉丝乙")
        self.assertEqual(c_item["cid"], "7000000000000000111")
        self.assertEqual(c_item["work_url"], "https://www.douyin.com/note/7000000000000000002")
        self.assertEqual(c_item["content"], "拍得太好了！")
        self.assertTrue(c_item["is_unread"])

        res_at_unread = dbrowse.extract_notifications_from_payloads(payloads, category="at", limit=20, unread_only=True)
        self.assertEqual(len(res_at_unread["items"]), 0)

        res_unread = dbrowse.extract_notifications_from_payloads(payloads, category="all", limit=2, unread_only=True)
        self.assertEqual(len(res_unread["items"]), 2)
        self.assertTrue(all(x["is_unread"] for x in res_unread["items"]))

    def test_notifications_subtypes_relation_and_online_status(self):
        """Item 6 regression: distinguish comment_work vs reply_comment, like_work vs like_comment, relation & online tags."""
        payloads = [{
            "status_code": 0,
            "notice_list_v2": [
                {
                    "nid_str": "n_c_work",
                    "type": 31,
                    "create_time": 1700010001,
                    "has_read": False,
                    "comment": {
                        "comment_type": 1,
                        "label_text": "",
                        "comment": {
                            "cid": "7000000000000000301",
                            "text": "这个视频很有启发",
                            "reply_id": "0",
                            "user": {"nickname": "测试读者A", "sec_uid": "MS4wLjAB_r1", "follow_status": 0},
                        },
                        "aweme": {"aweme_id": "7000000000000000011", "aweme_type": 0},
                    },
                },
                {
                    "nid_str": "n_c_reply",
                    "type": 31,
                    "create_time": 1700010002,
                    "has_read": False,
                    "comment": {
                        "comment_type": 2,
                        "label_text": "朋友",
                        "parent_id": "7000000000000000300",
                        "comment": {
                            "cid": "7000000000000000302",
                            "text": "同意你的看法",
                            "reply_id": "0",
                            "user": {"nickname": "好友用户B", "sec_uid": "MS4wLjAB_r2", "follow_status": 2, "follower_status": 1},
                        },
                        "reply_comment": {"cid": "7000000000000000300", "text": "我的原评论内容"},
                        "aweme": {"aweme_id": "7000000000000000011", "aweme_type": 0},
                    },
                },
                {
                    "nid_str": "n_l_work",
                    "type": 41,
                    "create_time": 1700010003,
                    "has_read": True,
                    "digg": {
                        "digg_type": 1,
                        "from_user": [{"nickname": "测试读者C", "sec_uid": "MS4wLjAB_r3", "follow_status": 0}],
                        "aweme": {"aweme_id": "7000000000000000012", "aweme_type": 0},
                    },
                },
                {
                    "nid_str": "n_l_comment",
                    "type": 41,
                    "create_time": 1700010004,
                    "has_read": False,
                    "digg": {
                        "digg_type": 3,
                        "real_cid": "7000000000000000401",
                        "comment": {"cid": "7000000000000000401", "text": "被点赞的评论文本"},
                        "from_user": [{"nickname": "互关用户D", "sec_uid": "MS4wLjAB_r4", "follow_status": 2, "follower_status": 1}],
                        "aweme": {"aweme_id": "7000000000000000012", "aweme_type": 0},
                    },
                },
            ],
        }]

        res = dbrowse.extract_notifications_from_payloads(payloads, category="all", limit=10)
        items = {it["notice_id"]: it for it in res["items"]}

        # comment_work
        self.assertEqual(items["n_c_work"]["subtype"], "comment_work")
        self.assertEqual(items["n_c_work"]["action_label"], "评论了你的作品")
        self.assertEqual(items["n_c_work"]["replied_comment_text"], "")
        self.assertEqual(items["n_c_work"]["parent_cid"], "")

        # reply_comment + label_text="朋友"
        self.assertEqual(items["n_c_reply"]["subtype"], "reply_comment")
        self.assertEqual(items["n_c_reply"]["action_label"], "回复了你的评论")
        self.assertEqual(items["n_c_reply"]["replied_comment_text"], "我的原评论内容")
        self.assertEqual(items["n_c_reply"]["parent_cid"], "7000000000000000300")
        self.assertEqual(items["n_c_reply"]["relation_label"], "朋友")

        # like_work
        self.assertEqual(items["n_l_work"]["subtype"], "like_work")
        self.assertEqual(items["n_l_work"]["action_label"], "赞了你的作品")
        self.assertEqual(items["n_l_work"]["target_cid"], "")

        # like_comment + mutual fallback relation_label
        self.assertEqual(items["n_l_comment"]["subtype"], "like_comment")
        self.assertEqual(items["n_l_comment"]["action_label"], "赞了你的评论")
        self.assertEqual(items["n_l_comment"]["target_cid"], "7000000000000000401")
        self.assertEqual(items["n_l_comment"]["cid"], "7000000000000000401")
        self.assertEqual(items["n_l_comment"]["liked_comment_text"], "被点赞的评论文本")
        self.assertEqual(items["n_l_comment"]["relation_label"], "互相关注")

        # DOM online status enrichment
        dbrowse.enrich_notifications_with_online_status(res["items"], {"好友用户B": "1小时前在线"})
        self.assertEqual(items["n_c_reply"]["online_status"], "1小时前在线")
        self.assertEqual(items["n_c_work"]["online_status"], "")

    def test_parse_feed_item_snapshot_fiber_primary_and_advance_settle(self):
        """Item 3 regression: React Fiber memoizedProps.item populates exact stats/state even when DOM action bar is lazy/empty."""
        raw_fiber = {
            "found": True,
            "url": "https://www.douyin.com/?recommend=1",
            "aweme_id": "7000000000000000081",
            "has_live_el": False,
            "live_hint_text": "",
            "author": "",
            "title": "",
            "digg_state": "",
            "digg_count": "",
            "collect_state": "",
            "collect_count": "",
            "comment_count": "",
            "fiber": {
                "aweme_id": "7000000000000000081",
                "aweme_type": 0,
                "title": "推荐流示例视频",
                "author": "推荐流作者",
                "author_sec_uid": "MS4wLjAB_feed_1",
                "follow_status": 0,
                "follower_status": 0,
                "digg_count": 131000,
                "comment_count": 3328,
                "collect_count": 11000,
                "share_count": 25000,
                "user_digged": 0,
                "user_collected": 1,
            },
        }
        parsed = dbrowse.parse_feed_item_snapshot(raw_fiber)
        self.assertTrue(parsed["found"])
        self.assertEqual(parsed["source"], "fiber")
        self.assertEqual(parsed["author"], "推荐流作者")
        self.assertEqual(parsed["author_sec_uid"], "MS4wLjAB_feed_1")
        self.assertEqual(parsed["digg_count"], 131000)
        self.assertEqual(parsed["comment_count"], 3328)
        self.assertEqual(parsed["collect_count"], 11000)
        self.assertEqual(parsed["share_count"], 25000)
        self.assertFalse(parsed["is_liked"])
        self.assertTrue(parsed["is_collected"])

        # Fallback to DOM when fiber is absent
        raw_dom = {
            "found": True,
            "url": "https://www.douyin.com/?recommend=1",
            "fiber": None,
            "aweme_id": "7000000000000000082",
            "has_live_el": False,
            "live_hint_text": "",
            "author": "DOM回退作者",
            "title": "DOM标题",
            "digg_state": "video-player-is-digged",
            "digg_count": "1.2万",
            "collect_state": "video-player-no-collect",
            "collect_count": "500",
            "comment_count": "98",
        }
        parsed_dom = dbrowse.parse_feed_item_snapshot(raw_dom)
        self.assertEqual(parsed_dom["source"], "dom")
        self.assertTrue(parsed_dom["is_liked"])
        self.assertFalse(parsed_dom["is_collected"])
        self.assertEqual(parsed_dom["digg_count"], "1.2万")

        # _advance_one_feed_item(--prev): waits briefly when slide flips vid before author/counts hydrate
        fake_cdp = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        fake_cdp.dispatch_key = lambda key, **kw: None
        seq = iter([
            {"found": True, "aweme_id": "7000000000000000082", "author": "后一条作者", "title": "T2", "is_live": False, "digg_count": 200, "comment_count": 10},
            {"found": True, "aweme_id": "7000000000000000081", "author": "", "title": "", "is_live": False, "digg_count": "", "comment_count": ""},
            {"found": True, "aweme_id": "7000000000000000081", "author": "上一条作者", "title": "T1", "is_live": False, "digg_count": 131000, "comment_count": 3328},
        ])
        with mock.patch.object(dbrowse, "read_active_feed_item", side_effect=lambda _c: next(seq)), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            moved, method, item = dbrowse._advance_one_feed_item(fake_cdp, direction="prev")
        self.assertTrue(moved)
        self.assertEqual(method, "key_ArrowUp")
        self.assertEqual(item["aweme_id"], "7000000000000000081")
        self.assertEqual(item["author"], "上一条作者")
        self.assertEqual(item["digg_count"], 131000)

    def test_follow_state_evaluation_and_outcome_classification(self):
        # Consistent not_following
        st1 = dbrowse.evaluate_follow_state(
            {"found": True, "text": "关注"},
            profile_xhr={"follow_status": 0, "follower_status": 0},
        )
        self.assertEqual(st1["state"], "not_following")
        self.assertTrue(st1["reliable"])
        self.assertFalse(dbrowse.is_follow_state_satisfied(st1["state"], unfollow=False))
        self.assertTrue(dbrowse.is_follow_state_satisfied(st1["state"], unfollow=True))

        # Consistent mutual
        st2 = dbrowse.evaluate_follow_state(
            {"found": True, "text": "互相关注"},
            profile_xhr={"follow_status": 1, "follower_status": 1},
        )
        self.assertEqual(st2["state"], "mutual")
        self.assertTrue(dbrowse.is_follow_state_satisfied(st2["state"], unfollow=False))
        self.assertFalse(dbrowse.is_follow_state_satisfied(st2["state"], unfollow=True))

        # DOM vs XHR conflict -> unclear (MUST refuse blind toggle!)
        st_conflict = dbrowse.evaluate_follow_state(
            {"found": True, "text": "已关注"},
            profile_xhr={"follow_status": 0, "follower_status": 0},
        )
        self.assertEqual(st_conflict["state"], "unclear")
        self.assertFalse(st_conflict["reliable"])
        self.assertIsNone(dbrowse.is_follow_state_satisfied(st_conflict["state"], unfollow=False))

        # Outcome: dual verified follow (exercises real cdpmod.translate_douyin_error)
        ok_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res={"http_status": 200, "status_code": 0, "status_msg": "", "follow_status": 1},
            submit_failures=[],
            state_after={"state": "following"},
        )
        self.assertTrue(ok_out["ok"])
        self.assertEqual(ok_out["ledger_status"], da.STATUS_CONFIRMED)
        self.assertTrue(ok_out["dual_verified"])
        self.assertEqual(ok_out["exit_code"], cdpmod.EXIT_OK)

        # Outcome: explicit backend rejection with real cdpmod.translate_douyin_error
        rej_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res={"http_status": 200, "status_code": 2053, "status_msg": "privacy_blocked"},
            submit_failures=[],
            state_after={"state": "not_following"},
            toast_text="由于对方隐私设置，无法关注",
        )
        self.assertFalse(rej_out["ok"])
        self.assertEqual(rej_out["ledger_status"], da.STATUS_FAILED_DEFINITE)
        self.assertEqual(rej_out["exit_code"], cdpmod.EXIT_FAILED_DEFINITE)
        self.assertEqual(rej_out["error_code"], 2053)
        self.assertEqual(rej_out["error_category"], "blocked_by_user")
        self.assertIn("隐私", rej_out["human_message"])
        self.assertFalse(rej_out["retryable"])
        self.assertEqual(rej_out["toast_text"], "由于对方隐私设置，无法关注")

        # Outcome: auth error -> pause_for_human + EXIT_CAPTCHA_OR_AUTH
        auth_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res={"http_status": 200, "status_code": 8, "status_msg": "未登录"},
            submit_failures=[],
            state_after={"state": "not_following"},
        )
        self.assertFalse(auth_out["ok"])
        self.assertTrue(auth_out["pause_for_human"])
        self.assertEqual(auth_out["error_category"], "auth_required")
        self.assertEqual(auth_out["exit_code"], cdpmod.EXIT_CAPTCHA_OR_AUTH)

        # Outcome: ambiguous (no XHR & no DOM flip) -> UNKNOWN_NEED_AUDIT
        amb_out = dbrowse.classify_follow_outcome(
            action_type="follow",
            unfollow=False,
            submit_res=None,
            submit_failures=[],
            state_after={"state": "not_following"},
        )
        self.assertFalse(amb_out["ok"])
        self.assertEqual(amb_out["ledger_status"], da.STATUS_UNKNOWN_NEED_AUDIT)
        self.assertEqual(amb_out["exit_code"], cdpmod.EXIT_UNKNOWN_AUDIT)

    def test_is_feed_item_live(self):
        self.assertTrue(dbrowse.is_feed_item_live({"has_live_el": True, "live_hint_text": ""}))
        self.assertTrue(dbrowse.is_feed_item_live({"has_live_el": False, "live_hint_text": "CCTV6 点击进入直播间"}))
        self.assertFalse(dbrowse.is_feed_item_live({"has_live_el": False, "live_hint_text": "正常短视频标题"}))

    def test_parse_chunked_search_stream_and_anchored_notice_regex(self):
        # 1. Hex-length-framed chunked JSON from /aweme/v1/web/general/search/stream/
        chunked_raw = (
            '12a\r\n'
            '{"status_code":0,"data":[{"aweme_info":{"aweme_id":"7000000000000000051","aweme_type":0,'
            '"desc":"流式搜索测试","author":{"nickname":"流式作者","sec_uid":"MS4wLjAB_s1","unique_id":"stream_u1"},'
            '"statistics":{"digg_count":99}}}]}\r\n'
            '8f\r\n'
            '{"status_code":0,"data":[{"user_list":[{"user_info":{"nickname":"流式用户","sec_uid":"MS4wLjAB_s2",'
            '"unique_id":"stream_u2","follow_status":0}}]}]}\r\n'
            '0\r\n\r\n'
        )
        parsed = dbrowse.parse_json_or_chunked_stream(chunked_raw)
        self.assertEqual(len(parsed), 2)
        works = dbrowse.extract_works_from_search_payloads(parsed, limit=5)
        self.assertEqual(len(works), 1)
        self.assertEqual(works[0]["author_sec_uid"], "MS4wLjAB_s1")
        self.assertEqual(works[0]["author_unique_id"], "stream_u1")
        users = dbrowse.extract_users_from_search_payloads(parsed, query="stream_u2", limit=5)
        self.assertEqual(len(users), 1)
        self.assertTrue(users[0]["exact_match"])

        # 2. Anchored NOTIFICATIONS_URL_RE rejects sub-endpoints like /notice/count/
        self.assertIsNotNone(dbrowse.NOTIFICATIONS_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/notice/?notice_group=960&count=10&is_mark_read=1"
        ))
        self.assertIsNone(dbrowse.NOTIFICATIONS_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/notice/count/?source=web"
        ))
        self.assertIsNone(dbrowse.NOTIFICATIONS_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/notice/unread/"
        ))
        self.assertFalse(dbrowse._has_notice_list_payload([{"status_code": 0, "count": 5}]))
        self.assertTrue(dbrowse._has_notice_list_payload([{"status_code": 0, "notice_list_v2": []}]))

    def test_network_capture_batch_drain_leaves_events_empty(self):
        fake = _FakeCDPClient("https://www.douyin.com/")
        fake.events = [
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r1",
                    "response": {"url": "https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id=x", "status": 200},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "r1"}},
        ]
        lc = dbrowse.ListNetworkCapture(dbrowse.POST_LIST_URL_RE)
        lc.drain(fake)
        self.assertEqual(fake.events, [])
        self.assertIn("r1", lc.finished)

        fake.events = [
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "r2",
                    "request": {"method": "POST", "url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/?a=1"},
                },
            },
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "r2",
                    "response": {"url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/?a=1", "status": 200},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "r2"}},
        ]
        mc = dbrowse.MultiNetworkCapture({"submit": dbrowse.FOLLOW_COMMIT_URL_RE}, submit_keys={"submit"})
        mc.drain(fake)
        self.assertEqual(fake.events, [])
        self.assertEqual(len(mc.submit_requests), 1)
        self.assertIn("r2", mc.finished)

    def test_select_worst_exit_code_severity_order(self):
        """Issue #20: strict severity ordering 3 > 6 > 5 > 4 > 2 > 1 > 0, never dropping non-zero to 0."""
        self.assertEqual(dbrowse._select_worst_exit_code(), cdpmod.EXIT_OK)
        self.assertEqual(dbrowse._select_worst_exit_code(cdpmod.EXIT_OK, cdpmod.EXIT_OK), cdpmod.EXIT_OK)

        ordered_desc = [
            cdpmod.EXIT_CAPTCHA_OR_AUTH,   # 3
            cdpmod.EXIT_UNKNOWN_AUDIT,     # 6
            cdpmod.EXIT_BLOCKED_GATE,      # 5
            cdpmod.EXIT_FAILED_DEFINITE,   # 4
            cdpmod.EXIT_INVALID_ARG,       # 2
            cdpmod.EXIT_RUNTIME_ERR,       # 1
            cdpmod.EXIT_OK,                # 0
        ]
        for i, higher in enumerate(ordered_desc):
            for lower in ordered_desc[i + 1:]:
                self.assertEqual(dbrowse._select_worst_exit_code(lower, higher), higher, msg=f"({lower}, {higher})")
                self.assertEqual(dbrowse._select_worst_exit_code(higher, lower), higher, msg=f"({higher}, {lower})")

        # Multi-code aggregation regardless of order
        self.assertEqual(dbrowse._select_worst_exit_code(0, 1, 2, 4, 5, 6), cdpmod.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(dbrowse._select_worst_exit_code(4, 6, 3, 5), cdpmod.EXIT_CAPTCHA_OR_AUTH)

        # Unexpected non-zero codes (e.g. EXIT_LOCK_BUSY=75 or unknown 99) never drop to EXIT_OK
        self.assertEqual(dbrowse._select_worst_exit_code(cdpmod.EXIT_OK, cdpmod.EXIT_LOCK_BUSY), cdpmod.EXIT_LOCK_BUSY)
        self.assertEqual(dbrowse._select_worst_exit_code(cdpmod.EXIT_LOCK_BUSY, cdpmod.EXIT_OK), cdpmod.EXIT_LOCK_BUSY)
        self.assertEqual(dbrowse._select_worst_exit_code(cdpmod.EXIT_LOCK_BUSY, cdpmod.EXIT_FAILED_DEFINITE), cdpmod.EXIT_FAILED_DEFINITE)
        self.assertEqual(dbrowse._select_worst_exit_code(cdpmod.EXIT_LOCK_BUSY, cdpmod.EXIT_UNKNOWN_AUDIT), cdpmod.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(dbrowse._select_worst_exit_code(cdpmod.EXIT_OK, 99), 99)
        self.assertEqual(dbrowse._select_worst_exit_code(99, cdpmod.EXIT_OK), 99)
        self.assertEqual(dbrowse._select_worst_exit_code(99, cdpmod.EXIT_FAILED_DEFINITE), cdpmod.EXIT_FAILED_DEFINITE)
        self.assertEqual(dbrowse._select_worst_exit_code(99, cdpmod.EXIT_UNKNOWN_AUDIT), cdpmod.EXIT_UNKNOWN_AUDIT)


class _FakeCDPClient:
    def __init__(self, url: str, target_id: str = "T_WORK"):
        self.url = url
        self.target_id = target_id
        self.events = []
        self.clicks = []
        self.calls = []
        self.closed = False

    def call(self, method, params=None, timeout=15.0):
        self.calls.append((method, params))
        if method == "Page.navigate" and params and params.get("url"):
            self.url = params["url"]
        return {}

    def bring_to_front(self):
        pass

    def pause_media(self):
        return 0

    def pump_events(self, duration=0.25):
        pass

    def eval_js(self, expr, await_promise=False, timeout=15.0):
        if expr.strip() == "location.href":
            return self.url
        return None

    def call_js_fn(self, fn_declaration, args=None, object_id=None, timeout=15.0):
        return self.eval_js(fn_declaration, await_promise=True, timeout=timeout)

    def human_click(self, x, y, **kwargs):
        self.clicks.append((x, y))

    def close(self):
        self.closed = True


class TestDouyinBrowseWorkflows(unittest.TestCase):
    def _make_follow_args(self, **overrides):
        base = {
            "target": "MS4wLjABAAAA_target_01",
            "unfollow": False,
            "task_id": "task_follow_01",
            "send": False,
            "dry_run": False,
            "audit_retry": False,
            "max_attempts": 2,
            "no_park": False,
            "reuse_if_loaded": False,
            "no_lock": True,
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_run_search_user_and_general_workflows(self):
        # 1. User search returns structured users with exact_match
        fake_cdp = _FakeCDPClient("https://www.douyin.com/search/creator_demo?type=user")

        class _FakeUserSearchNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["user_search"]:
                    self.payloads["user_search"].append({
                        "status_code": 0,
                        "user_list": [
                            {
                                "user_info": {
                                    "nickname": "示范达人",
                                    "sec_uid": "MS4wLjABAAAA_demo_1",
                                    "unique_id": "Creator_Demo",
                                    "short_id": "88001",
                                    "uid": "90001",
                                    "follower_count": 5000,
                                    "signature": "测试签名",
                                    "custom_verify": "认证达人",
                                    "follow_status": 0,
                                }
                            }
                        ],
                    })

        ns_user = argparse.Namespace(keyword="creator_demo", search_type="user", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeUserSearchNet):
            res, code = dbrowse.run_search(ns_user)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["search_type"], "user")
        self.assertEqual(res["source"], "xhr")
        self.assertEqual(res["exact_match_count"], 1)
        self.assertEqual(res["users"][0]["index"], 1)
        self.assertTrue(res["users"][0]["exact_match"])
        self.assertEqual(res["users"][0]["exact_match_field"], "unique_id")
        self.assertIn(("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS), fake_cdp.calls)
        mock_park.assert_called_once()

        # 2. General search returns enriched works AND matched_users
        fake_cdp2 = _FakeCDPClient("https://www.douyin.com/search/python?type=general")

        class _FakeGenSearchNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["search"]:
                    self.payloads["search"].append({
                        "status_code": 0,
                        "data": [
                            {
                                "user_list": [{
                                    "user_info": {
                                        "nickname": "Python讲师",
                                        "sec_uid": "MS4wLjABAAAA_py_1",
                                        "unique_id": "python",
                                        "short_id": "12345",
                                        "uid": "12345",
                                        "follower_count": 2000,
                                        "follow_status": 0,
                                    }
                                }],
                            },
                            {
                                "aweme_info": {
                                    "aweme_id": "7000000000000000010",
                                    "aweme_type": 0,
                                    "desc": "Python技巧合集",
                                    "author": {
                                        "nickname": "Python讲师",
                                        "sec_uid": "MS4wLjABAAAA_py_1",
                                        "unique_id": "python",
                                    },
                                    "statistics": {"digg_count": 321},
                                }
                            },
                        ],
                    })

        ns_gen = argparse.Namespace(keyword="python", search_type="general", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp2), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp2.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeGenSearchNet):
            res2, code2 = dbrowse.run_search(ns_gen)

        self.assertEqual(code2, cdpmod.EXIT_OK)
        self.assertEqual(res2["count"], 1)
        self.assertEqual(res2["works"][0]["author_sec_uid"], "MS4wLjABAAAA_py_1")
        self.assertEqual(res2["works"][0]["author_unique_id"], "python")
        self.assertEqual(len(res2["matched_users"]), 1)
        self.assertTrue(res2["matched_users"][0]["exact_match"])

    def test_run_profile_rich_and_private_likes_tab(self):
        prof_url = "https://www.douyin.com/user/MS4wLjABAAAA_priv_01"
        fake_cdp = _FakeCDPClient(prof_url)

        class _FakeProfileNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                # Deliberately inject /user/profile/self/ alongside /user/profile/other/ to prove
                # other-user profile NEVER gets polluted by self profile or follow_label="自己"!
                if not self.payloads["profile_self"]:
                    self.payloads["profile_self"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "错误自身账号",
                            "sec_uid": "MS4wLjABAAAA_self_99",
                            "unique_id": "self_id_99",
                            "aweme_count": 5,
                        },
                    })
                    self.raw_records["profile_self"].append({
                        "url": "https://www.douyin.com/aweme/v1/web/user/profile/self/",
                        "http_status": 200,
                        "payload": self.payloads["profile_self"][0],
                    })
                if not self.payloads["profile_other"]:
                    self.payloads["profile_other"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "隐私测试博主",
                            "sec_uid": "MS4wLjABAAAA_priv_01",
                            "unique_id": "priv_demo_01",
                            "signature": "简介文本",
                            "ip_location": "IP属地：北京",
                            "follower_count": 888,
                            "following_count": 20,
                            "total_favorited": 9999,
                            "aweme_count": 12,
                            "follow_status": 0,
                            "show_favorite_list": False,
                        },
                    })
                if not self.payloads["posts"]:
                    self.payloads["posts"].append({"status_code": 0, "aweme_list": []})

        ns = argparse.Namespace(target="MS4wLjABAAAA_priv_01", tab="likes", limit=10, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeProfileNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "隐私测试博主", "url": prof_url}), \
             mock.patch.object(dbrowse, "_click_profile_tab", return_value={"found": True, "text": "喜欢"}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "该用户喜欢列表不可见", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["profile_name"], "隐私测试博主")
        self.assertEqual(res["profile"]["sec_uid"], "MS4wLjABAAAA_priv_01")
        self.assertEqual(res["profile"]["follow_label"], "未关注")
        self.assertNotEqual(res["profile"]["follow_label"], "自己")
        self.assertEqual(res["profile"]["ip_location"], "IP属地：北京")
        self.assertEqual(res["profile"]["follower_count"], 888)
        self.assertEqual(res["tab"], "likes")
        self.assertTrue(res["tab_private"])
        self.assertTrue(len(res["tab_message"]) > 0)
        self.assertEqual(res["works"], [])
        self.assertEqual(res["count"], 0)
        mock_park.assert_called_once()

        # Verify extract_raw_profile_user strictly refuses mismatched sec_uid
        mismatched = dbrowse.extract_raw_profile_user(
            [{"user": {"nickname": "他人", "sec_uid": "MS4wLjAB_other"}}],
            expected_sec_uid="MS4wLjAB_expected",
        )
        self.assertIsNone(mismatched)

    def test_run_profile_other_posts_waits_for_delayed_post_xhr(self):
        """Bug 4a regression: do NOT break early on user-info + profile_other while aweme/post XHR arrives later."""
        prof_url = "https://www.douyin.com/user/MS4wLjABAAAA_delayed_01"
        fake_cdp = _FakeCDPClient(prof_url)
        collect_ticks = [0]

        class _DelayedPostsNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                collect_ticks[0] += 1
                # Tick 1: profile_other arrives first, posts XHR has NOT arrived yet
                if not self.payloads["profile_other"]:
                    self.payloads["profile_other"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "延迟加载博主",
                            "sec_uid": "MS4wLjABAAAA_delayed_01",
                            "unique_id": "delayed_u1",
                            "aweme_count": 19,
                            "follow_status": 1,
                            "secret": 0,
                        },
                    })
                # Tick 3: aweme/post XHR arrives later (~6.4s on Pi)
                if collect_ticks[0] >= 3 and not self.payloads["posts"]:
                    self.payloads["posts"].append({
                        "status_code": 0,
                        "has_more": 1,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000071", "aweme_type": 0, "desc": "延迟作品1", "author": {"nickname": "延迟加载博主"}},
                            {"aweme_id": "7000000000000000072", "aweme_type": 0, "desc": "延迟作品2", "author": {"nickname": "延迟加载博主"}},
                        ],
                    })

        # During ticks 1-2, user-info is visible in DOM while user-post-list has 0 links yet
        fake_cdp.eval_js = lambda expr, **kw: (
            prof_url if expr.strip() == "location.href" else {
                "has_info_dom": True,
                "has_posts_dom": False,
                "has_empty_or_private_dom": False,
            }
        )

        ns = argparse.Namespace(target="MS4wLjABAAAA_delayed_01", tab="posts", limit=2, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _DelayedPostsNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "延迟加载博主", "url": prof_url}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "xhr")
        self.assertEqual(res["profile_name"], "延迟加载博主")
        self.assertEqual(res["profile"]["follow_label"], "已关注")
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["aweme_count"], 19)
        self.assertTrue(res["has_more"])
        self.assertGreaterEqual(collect_ticks[0], 3)
        # Compact /aweme/post/ author lacks unique_id -> backfilled from profile.unique_id on tab="posts"
        self.assertEqual(res["works"][0]["author_unique_id"], "delayed_u1")
        self.assertEqual(res["works"][1]["author_unique_id"], "delayed_u1")

    def test_run_profile_self_likes_ignores_owner_lock_icon(self):
        prof_url = "https://www.douyin.com/user/self"
        fake_cdp = _FakeCDPClient(prof_url)

        class _FakeSelfLikesNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["profile_self"]:
                    self.payloads["profile_self"].append({
                        "status_code": 0,
                        "user": {
                            "nickname": "本人测试号",
                            "sec_uid": "MS4wLjAB_self_1",
                            "show_favorite_list": False,
                            "favorite_permission": 1,
                        },
                    })
                if not self.payloads["posts"]:
                    self.payloads["posts"].append({"status_code": 0, "aweme_list": []})
                if not self.payloads["likes"]:
                    self.payloads["likes"].append({
                        "status_code": 0,
                        "has_more": 0,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000061", "aweme_type": 0, "desc": "自己喜欢的视频", "author": {"nickname": "创作者X"}},
                        ],
                    })

        ns = argparse.Namespace(target="self", tab="likes", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeSelfLikesNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "本人测试号", "url": prof_url}), \
             mock.patch.object(dbrowse, "_click_profile_tab", return_value={"found": True, "has_lock_icon": True, "text": "喜欢"}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tab"], "likes")
        self.assertFalse(res["tab_private"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["works"][0]["aweme_id"], "7000000000000000061")
        # tab="likes" MUST NOT backfill profile.unique_id onto other creators' works
        self.assertEqual(res["works"][0]["author_unique_id"], "")

    def test_run_profile_favorites_tab_with_inertial_scroll(self):
        prof_url = "https://www.douyin.com/user/self"
        fake_cdp = _FakeCDPClient(prof_url)
        scroll_calls = []

        class _FakeFavNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["profile_self"]:
                    self.payloads["profile_self"].append({
                        "status_code": 0,
                        "user": {"nickname": "测试本人", "sec_uid": "MS4wLjAB_self", "aweme_count": 5},
                    })
                if not self.payloads["posts"]:
                    self.payloads["posts"].append({"status_code": 0, "aweme_list": []})
                if len(scroll_calls) == 0 and not self.payloads["favorites"]:
                    self.payloads["favorites"].append({
                        "status_code": 0,
                        "has_more": 1,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000021", "aweme_type": 0, "desc": "收藏1", "author": {"nickname": "作者1"}},
                        ],
                    })
                elif len(scroll_calls) >= 1 and len(self.payloads["favorites"]) < 2:
                    self.payloads["favorites"].append({
                        "status_code": 0,
                        "has_more": 0,
                        "aweme_list": [
                            {"aweme_id": "7000000000000000022", "aweme_type": 0, "desc": "收藏2", "author": {"nickname": "作者2"}},
                        ],
                    })

        def fake_scroll(cdp, delta_y=680, **kw):
            scroll_calls.append(delta_y)
            return {"ok": True, "moved": True, "reached_edge": False}

        ns = argparse.Namespace(target="self", tab="favorites", limit=2, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse.cdpmod, "human_scroll", side_effect=fake_scroll), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeFavNet), \
             mock.patch.object(dbrowse, "_read_profile_dom_info", return_value={"nickname": "测试本人", "url": prof_url}), \
             mock.patch.object(dbrowse, "_click_profile_tab", return_value={"found": True, "has_lock_icon": False, "text": "收藏"}), \
             mock.patch.object(dbrowse, "_read_profile_tab_dom_works", return_value={"items": [], "notice_text": "", "url": prof_url}):
            res, code = dbrowse.run_profile(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertEqual(res["tab"], "favorites")
        self.assertFalse(res["tab_private"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["aweme_count"], 5)
        self.assertFalse(res["has_more"])
        self.assertEqual([w["aweme_id"] for w in res["works"]], ["7000000000000000021", "7000000000000000022"])
        self.assertEqual(len(scroll_calls), 1)

    def test_run_search_retries_transient_login_expired_without_pausing(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/search/python?type=user")

        class _FakeUserSearchNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["user_search"]:
                    self.payloads["user_search"].append({
                        "status_code": 0,
                        "user_list": [{"user_info": {"nickname": "Python示例", "sec_uid": "MS4wLjAB_py_99", "unique_id": "python"}}],
                    })

        safety_seq = [
            {"captcha_detected": False, "login_expired": True, "unavailable": False, "url": fake_cdp.url},
            {"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url},
        ]
        ns = argparse.Namespace(keyword="python", search_type="user", limit=5, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", side_effect=safety_seq), \
             mock.patch.object(dbrowse.cdpmod, "log_safety_pause") as mock_pause, \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeUserSearchNet):
            res, code = dbrowse.run_search(ns)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        mock_pause.assert_not_called()

    def test_run_notifications_panel_not_opened_fails_with_exit_4(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/user/self")

        class _EmptyNotifNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                pass

        ns = argparse.Namespace(category="all", limit=10, unread_only=False, no_park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _EmptyNotifNet), \
             mock.patch.object(dbrowse, "_trigger_notifications_panel", return_value={"found": True, "panel_opened": False, "attempts": 2}), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            fake_cdp.eval_js = lambda expr, **kw: True
            # Speed up empty XHR wait loop
            orig_time = dbrowse.time.time
            ticks = [0.0]
            def fast_time():
                ticks[0] += 3.5
                return ticks[0]
            with mock.patch.object(dbrowse.time, "time", side_effect=fast_time):
                res, code = dbrowse.run_notifications(ns)

        self.assertEqual(code, cdpmod.EXIT_FAILED_DEFINITE)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "notifications_panel_not_opened")
        self.assertEqual(res["source"], "none")
        mock_park.assert_called_once()

    def test_run_notifications_workflow_work_tab_only(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/user/self")

        class _FakeNotifNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["notice"]:
                    self.payloads["notice"].append({
                        "status_code": 0,
                        "total_unread": 2,
                        "notice_list_v2": [
                            {
                                "nid_str": "nid_101",
                                "type": 31,
                                "create_time": 1700001000,
                                "has_read": False,
                                "comment": {
                                    "from_user": {"nickname": "互动用户A", "sec_uid": "MS4wLjAB_a1", "unique_id": "u_a1"},
                                    "comment": {"cid": "7000000000000000501", "text": "写得真清晰", "aweme_id": "7000000000000000005"},
                                    "aweme": {"aweme_id": "7000000000000000005", "aweme_type": 0},
                                },
                            },
                            {
                                "nid_str": "nid_102",
                                "type": 41,
                                "create_time": 1700001100,
                                "has_read": True,
                                "digg": {
                                    "from_user": [{"nickname": "互动用户B", "sec_uid": "MS4wLjAB_b1", "unique_id": "u_b1"}],
                                    "aweme": {"aweme_id": "7000000000000000005", "aweme_type": 0},
                                    "content": "赞了你的作品",
                                },
                            },
                        ],
                    })

        ns = argparse.Namespace(category="comment", limit=20, unread_only=True, no_park=False)
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNotifNet), \
             mock.patch.object(dbrowse, "_trigger_notifications_panel", return_value={"found": True, "x": 1120.0, "y": 32.0}):
            # Header hydration check returns True immediately
            fake_cdp.eval_js = lambda expr, **kw: True
            res, code = dbrowse.run_notifications(ns, db_path=Path(td) / "state.db")

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["unread_count"], 2)
        self.assertEqual(res["category"], "comment")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["items"][0]["notice_id"], "nid_101")
        self.assertEqual(res["items"][0]["cid"], "7000000000000000501")
        self.assertTrue(res["items"][0]["is_unread"])
        mock_park.assert_called_once()

    def test_run_follow_gates_already_dryrun_send_unfollow_and_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            send_env = Path(td) / "send.env"
            send_env.write_text("SEESTARS_ALLOW_SEND=0\n", encoding="utf-8")

            # 1. --send without --task-id -> EXIT_INVALID_ARG
            res, code = dbrowse.run_follow(
                self._make_follow_args(send=True, task_id=""),
                db_path=db_path,
                send_env_file=send_env,
            )
            self.assertEqual(code, cdpmod.EXIT_INVALID_ARG)
            self.assertEqual(res["error"], "missing_--task-id_required_for_--send")

            # 2. --send with send.env closed -> EXIT_BLOCKED_GATE
            res, code = dbrowse.run_follow(
                self._make_follow_args(send=True, task_id="t1"),
                db_path=db_path,
                send_env_file=send_env,
            )
            self.assertEqual(code, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res["error"], "blocked_by_send_env")

            # Open send.env for live workflow mocks
            send_env.write_text("SEESTARS_ALLOW_SEND=1\n", encoding="utf-8")
            sec_uid = "MS4wLjABAAAA_target_01"
            prof_url = f"https://www.douyin.com/user/{sec_uid}"

            # 3. Already following -> ZERO clicks, status="already", ledger marked CONFIRMED!
            fake_cdp = _FakeCDPClient(prof_url)
            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "已关注", "source": "e2e", "rect": {"x": 100, "y": 200, "width": 80, "height": 36}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=True, task_id="t_already"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_OK)
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "already")
            self.assertFalse(res["clicked"])
            self.assertEqual(fake_cdp.clicks, [])
            row = da.get_action("t_already", sec_uid, "follow", db_path=db_path)
            self.assertEqual(row["status"], da.STATUS_CONFIRMED)
            self.assertEqual(row["attempt_count"], 0)

            # 3B. --unfollow when already not_following -> ZERO clicks, status="already"
            fake_cdp_u = _FakeCDPClient(prof_url)
            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp_u), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注", "source": "e2e", "rect": {"x": 100, "y": 200, "width": 80, "height": 36}}):
                res_u, code_u = dbrowse.run_follow(
                    self._make_follow_args(unfollow=True, send=True, task_id="t_unfollow_already"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code_u, cdpmod.EXIT_OK)
            self.assertEqual(res_u["action"], "unfollow")
            self.assertEqual(res_u["status"], "already")
            self.assertEqual(fake_cdp_u.clicks, [])

            # 4. Dry-run when not_following -> ZERO clicks, zero ledger writes, status="would_click"
            fake_cdp2 = _FakeCDPClient(prof_url)
            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp2), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注", "source": "e2e", "rect": {"x": 100, "y": 200, "width": 80, "height": 36}}), \
                 mock.patch.object(dbrowse, "_prepare_follow_button_with_occlusion", return_value={"found": True, "source": "e2e", "click_point": {"x": 140.0, "y": 218.0}, "occlusion": {"ok": True}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=False, dry_run=True, task_id="t_dry"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_OK)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["status"], "would_click")
            self.assertEqual(fake_cdp2.clicks, [])
            self.assertIsNone(da.get_action("t_dry", sec_uid, "follow", db_path=db_path))

            # 5. Real --send -> single click + XHR confirmed + DOM flip -> CONFIRMED
            fake_cdp3 = _FakeCDPClient(prof_url)
            btn_states = [
                {"found": True, "text": "关注"},
                {"found": True, "text": "关注"},
                {"found": True, "text": "关注"},
                {"found": True, "text": "已关注"},
                {"found": True, "text": "已关注"},
            ]
            btn_iter = iter(btn_states)
            def next_btn(_cdp):
                return next(btn_iter, {"found": True, "text": "已关注"})

            class _FakeNetOk(dbrowse.MultiNetworkCapture):
                def collect(self, cdp, include_unfinished_submit=False):
                    if fake_cdp3.clicks and not self.raw_records["submit"]:
                        self.raw_records["submit"].append({
                            "url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/",
                            "http_status": 200,
                            "payload": {"status_code": 0, "follow_status": 1},
                        })

            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp3), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0), \
                 mock.patch.object(dbrowse.cdpmod, "capture_visible_toast", return_value=""), \
                 mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNetOk), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", side_effect=next_btn), \
                 mock.patch.object(dbrowse, "_prepare_follow_button_with_occlusion", return_value={"found": True, "source": "e2e", "click_point": {"x": 140.0, "y": 218.0}, "occlusion": {"ok": True}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=True, task_id="t_send_ok"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_OK)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dual_verified"])
            self.assertEqual(len(fake_cdp3.clicks), 1)
            row_ok = da.get_action("t_send_ok", sec_uid, "follow", db_path=db_path)
            self.assertEqual(row_ok["status"], da.STATUS_CONFIRMED)

            # 6. Real --send -> backend rejection surfaces real cdpmod human_message + toast -> FAILED_DEFINITE
            fake_cdp4 = _FakeCDPClient(prof_url)

            class _FakeNetRej(dbrowse.MultiNetworkCapture):
                def collect(self, cdp, include_unfinished_submit=False):
                    if fake_cdp4.clicks and not self.raw_records["submit"]:
                        self.raw_records["submit"].append({
                            "url": "https://www.douyin.com/aweme/v1/web/commit/follow/user/",
                            "http_status": 200,
                            "payload": {"status_code": 2053, "status_msg": "blocked_by_privacy"},
                        })

            with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
                 mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp4), \
                 mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": prof_url}), \
                 mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
                 mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0), \
                 mock.patch.object(dbrowse.cdpmod, "capture_visible_toast", return_value="由于对方隐私设置，当前无法关注"), \
                 mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNetRej), \
                 mock.patch.object(dbrowse, "_locate_follow_button_dom", return_value={"found": True, "text": "关注"}), \
                 mock.patch.object(dbrowse, "_prepare_follow_button_with_occlusion", return_value={"found": True, "source": "e2e", "click_point": {"x": 140.0, "y": 218.0}, "occlusion": {"ok": True}}):
                res, code = dbrowse.run_follow(
                    self._make_follow_args(send=True, task_id="t_send_rej"),
                    db_path=db_path,
                    send_env_file=send_env,
                )
            self.assertEqual(code, cdpmod.EXIT_FAILED_DEFINITE)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], 2053)
            self.assertEqual(res["error_category"], "blocked_by_user")
            self.assertIn("隐私", res["human_message"])
            self.assertFalse(res["retryable"])
            self.assertEqual(res["toast_text"], "由于对方隐私设置，当前无法关注")
            row_rej = da.get_action("t_send_rej", sec_uid, "follow", db_path=db_path)
            self.assertEqual(row_rej["status"], da.STATUS_FAILED_DEFINITE)

            # 7. Ledger UNKNOWN_NEED_AUDIT blocks re-send unless --audit-retry
            da.mark("t_audit_blk", sec_uid, "follow", da.STATUS_UNKNOWN_NEED_AUDIT, detail="prev_unknown", db_path=db_path)
            res_blk, code_blk = dbrowse.run_follow(
                self._make_follow_args(send=True, task_id="t_audit_blk", audit_retry=False),
                db_path=db_path,
                send_env_file=send_env,
            )
            self.assertEqual(code_blk, cdpmod.EXIT_BLOCKED_GATE)
            self.assertEqual(res_blk["error"], "blocked_by_ledger_state")

    def test_engage_single_load_captcha_abort_and_error_transparency(self):
        # 1. Clean single-load combo (like -> favorite -> comment)
        react_calls = []
        comment_calls = []
        def fake_react(act, ns):
            react_calls.append((act, ns.reuse_if_loaded, ns.no_park))
            return {"ok": True, "status": "would_click", "page_type": "article"}, 0
        def fake_comment(ns):
            comment_calls.append((ns.reuse_if_loaded, ns.no_park))
            return {"ok": True, "dry_run": True, "page_type": "article"}, 0

        args = argparse.Namespace(
            target="7000000000000000001",
            like=True, favorite=True, comment="好棒的剪辑",
            task_id="t1", type="auto", dedupe="any", author="示例账号",
            audit_retry=False, max_attempts=2, screenshot="none",
            reuse_if_loaded=False, no_park=False, send=False, dry_run=True,
        )
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res, code = dbrowse.run_engage(args)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["page_type"], "article")
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["human_message"], "")
        self.assertEqual(react_calls, [("like", False, True), ("favorite", True, True)])
        self.assertEqual(comment_calls, [(True, False)])

        # 2. Sub-step failure surfaces human_message, error_category, error_code, retryable
        def fake_comment_denied(ns):
            return {
                "ok": False,
                "error": "comment_rejected",
                "error_code": 3002123,
                "error_category": "permission_denied",
                "human_message": "作者限制评论（仅好友/部分用户可评或该作品已限制评论）",
                "retryable": False,
                "toast_text": "由于作者隐私设置，无法评论",
            }, cdpmod.EXIT_FAILED_DEFINITE

        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment_denied), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_err, code_err = dbrowse.run_engage(args)
        self.assertEqual(code_err, cdpmod.EXIT_FAILED_DEFINITE)
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["error_code"], 3002123)
        self.assertEqual(res_err["error_category"], "permission_denied")
        self.assertIn("作者限制评论", res_err["human_message"])
        self.assertFalse(res_err["retryable"])
        self.assertEqual(len(res_err["errors"]), 1)
        self.assertEqual(res_err["errors"][0]["step"], "comment")

        # 3. Captcha on step 1 MUST abort steps 2 & 3 immediately
        react_calls.clear()
        comment_calls.clear()
        def fake_react_cap(act, ns):
            react_calls.append(act)
            return {"ok": False, "error": "captcha_detected"}, cdpmod.EXIT_CAPTCHA_OR_AUTH
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react_cap), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment), \
             mock.patch.object(dbrowse.cdpmod, "get_work_tab", side_effect=RuntimeError("mock")), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res2, code2 = dbrowse.run_engage(args)
        self.assertEqual(code2, cdpmod.EXIT_CAPTCHA_OR_AUTH)
        self.assertEqual(react_calls, ["like"])
        self.assertEqual(comment_calls, [])
        self.assertEqual(res2["aborted_reason"], "like_captcha_or_auth")

    def test_engage_single_cdp_session_reuse(self):
        """When step handlers accept cdp_client, run_engage opens 1 WS session and parks once."""
        shared_seen = []
        closed = []
        parked = []
        created = []

        class _FakeSharedCDP:
            def __init__(self, ws_url, role="work", target_id="T_ENG", **kw):
                created.append((ws_url, role, target_id))
                self.target_id = target_id
                self.role = role
                self.events = []

            def close(self):
                closed.append(True)

        def fake_react_shared(act, ns, cdp_client=None):
            shared_seen.append((act, cdp_client, ns.no_park))
            return {"ok": True, "status": "would_click", "page_type": "video"}, 0

        def fake_comment_shared(ns, cdp_client=None):
            shared_seen.append(("comment", cdp_client, ns.no_park))
            return {"ok": True, "dry_run": True, "page_type": "video"}, 0

        args = argparse.Namespace(
            target="7000000000000000001",
            like=True, favorite=True, comment="单会话测试评论",
            task_id="t_single_ws", type="auto", dedupe="any", author="示例账号",
            audit_retry=False, max_attempts=2, screenshot="none",
            reuse_if_loaded=False, no_park=False, send=False, dry_run=True,
        )
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "T_ENG", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", _FakeSharedCDP), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", side_effect=lambda c, tid: parked.append(tid) or {"parked": True}), \
             mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react_shared), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=fake_comment_shared), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res, code = dbrowse.run_engage(args)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(len(created), 1, "engage must open exactly 1 CDPClient session")
        self.assertEqual(len(closed), 1, "engage must close the shared CDPClient once")
        self.assertEqual(parked, ["T_ENG"], "engage must park work Tab once at the end")
        self.assertEqual(len(shared_seen), 3)
        self.assertIsNotNone(shared_seen[0][1])
        self.assertIs(shared_seen[0][1], shared_seen[1][1])
        self.assertIs(shared_seen[1][1], shared_seen[2][1])
        self.assertTrue(all(np is True for _, _, np in shared_seen))

    def test_engage_multi_step_worst_exit_code_matrix(self):
        """Issue #20: multi-step engage aggregates exit codes by severity priority and aligns primary error fields."""
        def _make_args(**overrides):
            base = dict(
                target="7000000000000000001",
                like=True, favorite=False, comment="测试多步退出码聚合",
                task_id="t_matrix", type="auto", dedupe="same-text", author="示例账号",
                audit_retry=False, max_attempts=2, screenshot="none",
                reuse_if_loaded=False, no_park=False, send=False, dry_run=True,
            )
            base.update(overrides)
            return argparse.Namespace(**base)

        # 1. like=4 (FAILED_DEFINITE) + comment=6 (UNKNOWN_NEED_AUDIT) -> MUST return 6 with comment as primary error
        like_4 = (
            {
                "ok": False,
                "error": "like_button_not_found",
                "error_code": 4001,
                "error_category": "target_missing",
                "human_message": "未找到点赞按钮",
                "retryable": True,
                "page_type": "video",
            },
            cdpmod.EXIT_FAILED_DEFINITE,
        )
        comment_6 = (
            {
                "ok": False,
                "error": "comment_verify_timeout",
                "error_code": None,
                "error_category": "unknown",
                "human_message": "评论提交后未在限定时间内确认，请先只读审计",
                "retryable": False,
                "page_type": "video",
            },
            cdpmod.EXIT_UNKNOWN_AUDIT,
        )
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=lambda act, ns: like_4), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: comment_6), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_46, code_46 = dbrowse.run_engage(_make_args())
        self.assertEqual(code_46, cdpmod.EXIT_UNKNOWN_AUDIT)
        self.assertFalse(res_46["ok"])
        self.assertEqual(res_46["error_code"], None)
        self.assertEqual(res_46["error_category"], "unknown")
        self.assertIn("只读审计", res_46["human_message"])
        self.assertFalse(res_46["retryable"])
        self.assertEqual([e["step"] for e in res_46["errors"]], ["like", "comment"])
        self.assertEqual(res_46["results"]["like"]["exit_code"], cdpmod.EXIT_FAILED_DEFINITE)
        self.assertEqual(res_46["results"]["comment"]["exit_code"], cdpmod.EXIT_UNKNOWN_AUDIT)

        # 2. like=4 + comment=5 (BLOCKED_GATE) -> MUST return 5 with comment as primary error
        comment_5 = (
            {
                "ok": False,
                "error": "blocked_by_ledger_state",
                "error_code": 5001,
                "error_category": "blocked_gate",
                "human_message": "账本状态阻塞本次评论",
                "retryable": False,
                "page_type": "video",
            },
            cdpmod.EXIT_BLOCKED_GATE,
        )
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=lambda act, ns: like_4), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: comment_5), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_45, code_45 = dbrowse.run_engage(_make_args())
        self.assertEqual(code_45, cdpmod.EXIT_BLOCKED_GATE)
        self.assertFalse(res_45["ok"])
        self.assertEqual(res_45["error_code"], 5001)
        self.assertEqual(res_45["error_category"], "blocked_gate")
        self.assertIn("账本状态阻塞", res_45["human_message"])
        self.assertFalse(res_45["retryable"])
        self.assertEqual([e["step"] for e in res_45["errors"]], ["like", "comment"])

        # 3. like=6 (UNKNOWN_NEED_AUDIT) + comment=4 (FAILED_DEFINITE) -> MUST stay 6 with like as primary error
        like_6 = (
            {
                "ok": False,
                "error": "like_verify_timeout",
                "error_code": 6001,
                "error_category": "unknown",
                "human_message": "点赞结果待核验",
                "retryable": False,
                "page_type": "video",
            },
            cdpmod.EXIT_UNKNOWN_AUDIT,
        )
        comment_4 = (
            {
                "ok": False,
                "error": "comment_rejected",
                "error_code": 3002123,
                "error_category": "permission_denied",
                "human_message": "作者限制评论",
                "retryable": False,
                "page_type": "video",
            },
            cdpmod.EXIT_FAILED_DEFINITE,
        )
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=lambda act, ns: like_6), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: comment_4), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_64, code_64 = dbrowse.run_engage(_make_args())
        self.assertEqual(code_64, cdpmod.EXIT_UNKNOWN_AUDIT)
        self.assertFalse(res_64["ok"])
        self.assertEqual(res_64["error_code"], 6001)
        self.assertEqual(res_64["error_category"], "unknown")
        self.assertIn("点赞结果待核验", res_64["human_message"])
        self.assertEqual([e["step"] for e in res_64["errors"]], ["like", "comment"])

        # 4. like=6 + favorite=5 (write_fuse_tripped hard gate) + comment(skipped) -> aborts & parks, MUST keep 6 (never downgrade 6 to 5)
        parked_65 = []
        comment_called_65 = []
        def fake_react_65(act, ns):
            if act == "like":
                return like_6
            return (
                {
                    "ok": False,
                    "error": "write_fuse_tripped",
                    "error_code": None,
                    "error_category": "write_fuse",
                    "human_message": "写熔断已触发",
                    "retryable": False,
                },
                cdpmod.EXIT_BLOCKED_GATE,
            )
        fake_park_cdp = _FakeCDPClient("https://www.douyin.com/video/7000000000000000001", target_id="T_PARK_65")
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react_65), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: comment_called_65.append(True) or ({"ok": True}, 0)), \
             mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "T_PARK_65", "url": fake_park_cdp.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_park_cdp), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", side_effect=lambda c, tid: parked_65.append(tid) or {"parked": True}), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_65, code_65 = dbrowse.run_engage(_make_args(favorite=True))
        self.assertEqual(code_65, cdpmod.EXIT_UNKNOWN_AUDIT)
        self.assertEqual(res_65["aborted_reason"], "favorite_write_fuse_tripped")
        self.assertEqual(comment_called_65, [])
        self.assertEqual(parked_65, ["T_PARK_65"])
        self.assertEqual(res_65["error_code"], 6001)
        self.assertIn("点赞结果待核验", res_65["human_message"])

        # 5. like=4 + favorite=3 (CAPTCHA_OR_AUTH) + comment(skipped) -> immediate abort & park, returns 3 with favorite as primary error
        parked_43 = []
        comment_called_43 = []
        def fake_react_43(act, ns):
            if act == "like":
                return like_4
            return (
                {
                    "ok": False,
                    "error": "captcha_detected",
                    "error_code": 3001,
                    "error_category": "captcha_required",
                    "human_message": "触发安全验证，请人工接管",
                    "retryable": False,
                },
                cdpmod.EXIT_CAPTCHA_OR_AUTH,
            )
        fake_park_cdp_43 = _FakeCDPClient("https://www.douyin.com/video/7000000000000000001", target_id="T_PARK_43")
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=fake_react_43), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: comment_called_43.append(True) or ({"ok": True}, 0)), \
             mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "T_PARK_43", "url": fake_park_cdp_43.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_park_cdp_43), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", side_effect=lambda c, tid: parked_43.append(tid) or {"parked": True}), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_43, code_43 = dbrowse.run_engage(_make_args(favorite=True))
        self.assertEqual(code_43, cdpmod.EXIT_CAPTCHA_OR_AUTH)
        self.assertFalse(res_43["ok"])
        self.assertEqual(res_43["aborted_reason"], "favorite_captcha_or_auth")
        self.assertEqual(comment_called_43, [])
        self.assertEqual(parked_43, ["T_PARK_43"])
        self.assertEqual(res_43["error_code"], 3001)
        self.assertEqual(res_43["error_category"], "captcha_required")
        self.assertIn("安全验证", res_43["human_message"])
        self.assertFalse(res_43["retryable"])
        self.assertEqual([e["step"] for e in res_43["errors"]], ["like", "favorite"])

        # 6. like=0 (ok=True) + comment=0 (ok=True) -> clean success 0
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=lambda act, ns: ({"ok": True, "page_type": "video"}, cdpmod.EXIT_OK)), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: ({"ok": True, "page_type": "video"}, cdpmod.EXIT_OK)), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_00, code_00 = dbrowse.run_engage(_make_args())
        self.assertEqual(code_00, cdpmod.EXIT_OK)
        self.assertTrue(res_00["ok"])
        self.assertEqual(res_00["errors"], [])
        self.assertIsNone(res_00["error_code"])
        self.assertIsNone(res_00["error_category"])
        self.assertEqual(res_00["human_message"], "")

        # 7. Step returns code=0 with ok=False -> MUST NOT return EXIT_OK; escalates to non-zero (4) or higher step (6)
        soft_fail_0 = ({"ok": False, "error": "soft_fail", "error_category": "unknown", "human_message": "隐性失败"}, cdpmod.EXIT_OK)
        with mock.patch.object(dbrowse.dr, "run_react", side_effect=lambda act, ns: soft_fail_0), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: ({"ok": True}, cdpmod.EXIT_OK)), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_0f, code_0f = dbrowse.run_engage(_make_args())
        self.assertEqual(code_0f, cdpmod.EXIT_FAILED_DEFINITE)
        self.assertFalse(res_0f["ok"])
        self.assertEqual(res_0f["human_message"], "隐性失败")

        with mock.patch.object(dbrowse.dr, "run_react", side_effect=lambda act, ns: soft_fail_0), \
             mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: comment_6), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0):
            res_0f6, code_0f6 = dbrowse.run_engage(_make_args())
        self.assertEqual(code_0f6, cdpmod.EXIT_UNKNOWN_AUDIT)
        self.assertFalse(res_0f6["ok"])
        self.assertIn("只读审计", res_0f6["human_message"])

    def test_cli_subparser_registration(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="cmd", required=True)
        dbrowse.register_browse_subparsers(sub)

        # search --type user and --search-type user both map to search_type
        ns1 = parser.parse_args(["search", "demo_kw", "--type", "user", "--limit", "5"])
        self.assertEqual(ns1.search_type, "user")
        self.assertEqual(ns1.limit, 5)
        ns2 = parser.parse_args(["search", "demo_kw", "--search-type", "video"])
        self.assertEqual(ns2.search_type, "video")

        # profile --tab
        ns3 = parser.parse_args(["profile", "self", "--tab", "likes", "--limit", "12"])
        self.assertEqual(ns3.tab, "likes")
        self.assertEqual(ns3.limit, 12)
        ns4 = parser.parse_args(["profile", "--tab", "favorites"])
        self.assertEqual(ns4.target, "self")
        self.assertEqual(ns4.tab, "favorites")

        # notifications
        ns5 = parser.parse_args(["notifications", "--category", "comment", "--limit", "15", "--unread-only"])
        self.assertEqual(ns5.category, "comment")
        self.assertEqual(ns5.limit, 15)
        self.assertTrue(ns5.unread_only)

        # follow
        ns6 = parser.parse_args(["follow", "MS4wLjABAAAA_test", "--unfollow", "--send", "--task-id", "t99", "--reuse-if-loaded"])
        self.assertEqual(ns6.target, "MS4wLjABAAAA_test")
        self.assertTrue(ns6.unfollow)
        self.assertTrue(ns6.send)
        self.assertEqual(ns6.task_id, "t99")
        self.assertTrue(ns6.reuse_if_loaded)

        # follow --send and --dry-run mutually exclusive
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["follow", "MS4wLjABAAAA_test", "--send", "--dry-run"])

        # engage --type article accepted; default --dedupe is same-text and --author help uses DOUYIN_BOT_SELF_NICKNAME
        ns7 = parser.parse_args(["engage", "7000000000000000001", "--type", "article", "--like"])
        self.assertEqual(ns7.type, "article")
        self.assertTrue(ns7.like)
        self.assertEqual(ns7.dedupe, "same-text")
        ns7_any = parser.parse_args(["engage", "7000000000000000001", "--comment", "hi", "--dedupe", "any"])
        self.assertEqual(ns7_any.dedupe, "any")
        eng_help = sub.choices["engage"].format_help()
        self.assertIn("DOUYIN_BOT_SELF_NICKNAME", eng_help)
        self.assertNotIn("DOUYIN_SELF_NICKNAME", eng_help)

        # run_engage defaults sub-comment dedupe to "same-text" when omitted from Namespace
        seen_dedupes = []
        with mock.patch.object(dbrowse.dc, "run_comment", side_effect=lambda ns: seen_dedupes.append(ns.dedupe) or ({"ok": True, "dry_run": True}, 0)):
            eng_res, eng_code = dbrowse.run_engage(argparse.Namespace(
                target="7000000000000000001", like=False, favorite=False, comment="默认查重测试",
                task_id="", type="auto", author="示例账号", send=False, dry_run=True,
            ))
        self.assertEqual(eng_code, 0)
        self.assertTrue(eng_res["ok"])
        self.assertEqual(seen_dedupes, ["same-text"])

        # feed --browse / --dwell / --timeout / --heartbeat defaults and overrides
        ns_feed_def = parser.parse_args(["feed"])
        self.assertEqual(ns_feed_def.browse, 0)
        self.assertEqual(ns_feed_def.dwell, "1.8,4.0")
        self.assertEqual(ns_feed_def.timeout, 90.0)
        self.assertEqual(ns_feed_def.heartbeat, 5.0)
        self.assertTrue(ns_feed_def.skip_live)

        ns_feed_b = parser.parse_args([
            "feed", "--source", "follow", "--browse", "5", "--dwell", "1.5,3.2",
            "--timeout", "60", "--heartbeat", "3.5", "--no-skip-live", "--park", "--no-lock",
        ])
        self.assertEqual(ns_feed_b.source, "follow")
        self.assertEqual(ns_feed_b.browse, 5)
        self.assertEqual(ns_feed_b.dwell, "1.5,3.2")
        self.assertEqual(ns_feed_b.timeout, 60.0)
        self.assertEqual(ns_feed_b.heartbeat, 3.5)
        self.assertFalse(ns_feed_b.skip_live)
        self.assertTrue(ns_feed_b.park)
        self.assertTrue(ns_feed_b.no_lock)

        # hotboard defaults and overrides
        ns_hot_def = parser.parse_args(["hotboard"])
        self.assertEqual(ns_hot_def.limit, 20)
        self.assertFalse(ns_hot_def.include_trending)
        self.assertFalse(ns_hot_def.no_park)
        self.assertEqual(ns_hot_def.timeout, 25.0)
        self.assertEqual(ns_hot_def.heartbeat, 5.0)
        self.assertFalse(ns_hot_def.no_lock)

        ns_hot_opt = parser.parse_args([
            "hotboard", "--limit", "30", "--include-trending", "--no-park",
            "--timeout", "18", "--heartbeat", "4", "--no-lock",
        ])
        self.assertEqual(ns_hot_opt.limit, 30)
        self.assertTrue(ns_hot_opt.include_trending)
        self.assertTrue(ns_hot_opt.no_park)
        self.assertEqual(ns_hot_opt.timeout, 18.0)
        self.assertEqual(ns_hot_opt.heartbeat, 4.0)
        self.assertTrue(ns_hot_opt.no_lock)

    def test_profile_location_fields_and_self_ip_location_fallback(self):
        # 1. /user/profile/self/ omits ip_location but provides province/city/district/location
        prof_self = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号A",
                    "sec_uid": "MS4wLjAB_self_loc1",
                    "location": "北京",
                    "province": "北京",
                    "city": "北京",
                    "district": "海淀",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_self["ip_location"], "北京·海淀")
        self.assertEqual(prof_self["location"], "北京")
        self.assertEqual(prof_self["province"], "北京")
        self.assertEqual(prof_self["city"], "北京")
        self.assertEqual(prof_self["district"], "海淀")

        # 2. Duplicate province/city without district -> never "北京·北京"
        prof_dedup = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号B",
                    "sec_uid": "MS4wLjAB_self_loc2",
                    "province": "北京",
                    "city": "北京",
                    "district": "",
                    "location": "",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_dedup["ip_location"], "北京")

        # 3. Province with "市" suffix deduplicates against city ("北京市" + "北京" + "朝阳区")
        prof_suffix = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号C",
                    "sec_uid": "MS4wLjAB_self_loc3",
                    "province": "北京市",
                    "city": "北京",
                    "district": "朝阳区",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_suffix["ip_location"], "北京市·朝阳区")

        # 4. location-only fallback ("上海·浦东")
        prof_loc_only = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "自测账号D",
                    "sec_uid": "MS4wLjAB_self_loc4",
                    "location": "上海·浦东",
                },
            }],
            is_self=True,
        )
        self.assertEqual(prof_loc_only["ip_location"], "上海·浦东")

        # 5. Explicit XHR ip_location on /user/profile/other/ is NEVER overwritten by fallback
        prof_other = dbrowse.parse_profile_detail(
            [{
                "status_code": 0,
                "user": {
                    "nickname": "他人账号E",
                    "sec_uid": "MS4wLjAB_other_loc5",
                    "ip_location": "IP属地：广东",
                    "province": "北京",
                    "city": "北京",
                    "district": "海淀",
                },
            }],
            is_self=False,
        )
        self.assertEqual(prof_other["ip_location"], "IP属地：广东")
        self.assertEqual(prof_other["city"], "北京")
        self.assertEqual(prof_other["district"], "海淀")

        # 6. DOM ip_location fallback preserved when XHR ip_location is absent
        prof_dom_ip = dbrowse.parse_profile_detail(
            [{"status_code": 0, "user": {"nickname": "他人账号F", "sec_uid": "MS4wLjAB_other_loc6"}}],
            dom_profile={"ip_location": "深圳 南山"},
            is_self=False,
        )
        self.assertEqual(prof_dom_ip["ip_location"], "深圳 南山")

    def test_backfill_profile_works_author_unique_id(self):
        profile = {"sec_uid": "MS4wLjAB_owner_1", "unique_id": "owner_uid_1"}
        works = [
            {"aweme_id": "7000000000000000101", "author_sec_uid": "MS4wLjAB_owner_1", "author_unique_id": ""},
            {"aweme_id": "7000000000000000102", "author_sec_uid": "", "author_unique_id": ""},
            {"aweme_id": "7000000000000000103", "author_sec_uid": "MS4wLjAB_coauthor_2", "author_unique_id": ""},
            {"aweme_id": "7000000000000000104", "author_sec_uid": "MS4wLjAB_owner_1", "author_unique_id": "existing_uid"},
        ]
        # likes/favorites tabs MUST NOT backfill
        likes_copy = [dict(w) for w in works]
        dbrowse.backfill_profile_works_author_unique_id(likes_copy, profile, tab="likes")
        self.assertEqual(likes_copy[0]["author_unique_id"], "")
        self.assertEqual(likes_copy[1]["author_unique_id"], "")

        fav_copy = [dict(w) for w in works]
        dbrowse.backfill_profile_works_author_unique_id(fav_copy, profile, tab="favorites")
        self.assertEqual(fav_copy[0]["author_unique_id"], "")

        # posts tab backfills matching/empty sec_uid, leaves co-author and existing unique_id untouched
        posts_copy = [dict(w) for w in works]
        dbrowse.backfill_profile_works_author_unique_id(posts_copy, profile, tab="posts")
        self.assertEqual(posts_copy[0]["author_unique_id"], "owner_uid_1")
        self.assertEqual(posts_copy[1]["author_unique_id"], "owner_uid_1")
        self.assertEqual(posts_copy[2]["author_unique_id"], "")
        self.assertEqual(posts_copy[3]["author_unique_id"], "existing_uid")

    def test_notifications_online_status_hydration_and_nickname_cleanup(self):
        # 1. Pure nickname cleaning & enrichment (strips badges/newlines without mutilating real names like '老朋友')
        self.assertEqual(dbrowse.clean_notification_dom_nickname("示例用户A\n朋友\n1小时前在线"), "示例用户A")
        self.assertEqual(dbrowse.clean_notification_dom_nickname("示例用户B 朋友"), "示例用户B")
        self.assertEqual(dbrowse.clean_notification_dom_nickname("老朋友"), "老朋友")

        items = [
            {"notice_id": "n1", "online_status": "", "from_user": {"nickname": "示例用户A"}},
            {"notice_id": "n2", "online_status": "", "from_user": {"nickname": "示例用户B"}},
            {"notice_id": "n3", "online_status": "", "from_user": {"nickname": "老朋友"}},
        ]
        dbrowse.enrich_notifications_with_online_status(
            items,
            {
                "示例用户A\n朋友": "1小时前在线",
                "示例用户B 朋友": "5分钟前活跃",
                "老朋友": "刚刚在线",
            },
        )
        self.assertEqual(items[0]["online_status"], "1小时前在线")
        self.assertEqual(items[1]["online_status"], "5分钟前活跃")
        self.assertEqual(items[2]["online_status"], "刚刚在线")

        # 2. _read_notifications_dom_online_map scans div.dGX2pCQi / active regex & returns dict safely
        captured_exprs = []
        fake_cdp = _FakeCDPClient("https://www.douyin.com/user/self")
        pump_log = []

        def _rec_pump(duration=0.25):
            pump_log.append(duration)

        def _fake_eval(expr, **kw):
            captured_exprs.append(expr)
            if "ONLINE_EXACT_RE" in expr:
                return {"互动用户A": "1小时前在线", "互动用户B": "12分钟前活跃"}
            return True

        fake_cdp.pump_events = _rec_pump
        fake_cdp.eval_js = _fake_eval

        class _FakeNotifOnlineNet(dbrowse.MultiNetworkCapture):
            def collect(self, cdp, include_unfinished_submit=False):
                if not self.payloads["notice"]:
                    self.payloads["notice"].append({
                        "status_code": 0,
                        "total_unread": 1,
                        "notice_list_v2": [
                            {
                                "nid_str": "nid_on_1",
                                "type": 31,
                                "create_time": 1700002000,
                                "has_read": False,
                                "comment": {
                                    "from_user": {"nickname": "互动用户A", "sec_uid": "MS4wLjAB_a1"},
                                    "comment": {"cid": "7000000000000000601", "text": "不错", "aweme_id": "7000000000000000008"},
                                    "aweme": {"aweme_id": "7000000000000000008", "aweme_type": 0},
                                },
                            },
                            {
                                "nid_str": "nid_on_2",
                                "type": 41,
                                "create_time": 1700002100,
                                "has_read": True,
                                "digg": {
                                    "from_user": [{"nickname": "互动用户B", "sec_uid": "MS4wLjAB_b1"}],
                                    "aweme": {"aweme_id": "7000000000000000008", "aweme_type": 0},
                                },
                            },
                        ],
                    })

        ns = argparse.Namespace(category="all", limit=20, unread_only=False, no_park=False)
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}), \
             mock.patch.object(dbrowse, "MultiNetworkCapture", _FakeNotifOnlineNet), \
             mock.patch.object(dbrowse, "_trigger_notifications_panel", return_value={"found": True, "panel_opened": True, "attempts": 1}), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            res, code = dbrowse.run_notifications(ns, db_path=Path(td) / "state.db")

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertIn(0.60, pump_log)
        self.assertTrue(any("前(?:在线|活跃)" in e for e in captured_exprs))
        self.assertTrue(all("dGX2pCQi" not in e for e in captured_exprs))
        self.assertEqual(res["items"][0]["online_status"], "1小时前在线")
        self.assertEqual(res["items"][1]["online_status"], "12分钟前活跃")

    def test_wrap_handler_and_follow_handler_emit_json_on_unhandled_exception(self):
        # 1. _wrap_handler catches unhandled fn() exception -> valid JSON on stdout + EXIT_RUNTIME_ERR
        def _boom(_args):
            raise RuntimeError("cdp websocket reset by peer")

        handler = dbrowse._wrap_handler("feed", _boom)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            handler(argparse.Namespace(no_lock=True))
        self.assertEqual(cm.exception.code, cdpmod.EXIT_RUNTIME_ERR)
        payload = json.loads(buf.getvalue().strip())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "runtime_error")
        self.assertIn("cdp websocket reset by peer", payload["detail"])

        # 2. _wrap_handler catches ensure_locked exception too
        buf_lock = io.StringIO()
        with mock.patch.object(dbrowse.cdpmod, "ensure_locked", side_effect=OSError("lock exec failed")), \
             contextlib.redirect_stdout(buf_lock), \
             self.assertRaises(SystemExit) as cm_lock:
            handler(argparse.Namespace(no_lock=False))
        self.assertEqual(cm_lock.exception.code, cdpmod.EXIT_RUNTIME_ERR)
        payload_lock = json.loads(buf_lock.getvalue().strip())
        self.assertFalse(payload_lock["ok"])
        self.assertEqual(payload_lock["error"], "runtime_error")
        self.assertIn("lock exec failed", payload_lock["detail"])

        # 3. _follow_handler catches unhandled run_follow exception -> valid JSON on stdout + EXIT_RUNTIME_ERR
        buf_f = io.StringIO()
        f_args = argparse.Namespace(
            target="MS4wLjABAAAA_target_01",
            unfollow=False,
            send=False,
            task_id="",
            no_lock=True,
        )
        with mock.patch.object(dbrowse, "run_follow", side_effect=TimeoutError("cdp eval timeout")), \
             contextlib.redirect_stdout(buf_f), \
             self.assertRaises(SystemExit) as cm_f:
            dbrowse._follow_handler(f_args)
        self.assertEqual(cm_f.exception.code, cdpmod.EXIT_RUNTIME_ERR)
        payload_f = json.loads(buf_f.getvalue().strip())
        self.assertFalse(payload_f["ok"])
        self.assertEqual(payload_f["action"], "follow")
        self.assertEqual(payload_f["error"], "runtime_error")
        self.assertIn("cdp eval timeout", payload_f["detail"])


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += max(0.0, float(dt))


class TestFeedBrowseAndHotboard(unittest.TestCase):
    def _make_feed_item(
        self,
        aid: str,
        *,
        author: str = "测试博主",
        title: str = "示例视频",
        is_live: bool = False,
        duration: float = 18.5,
        digg: int = 1200,
        comment: int = 88,
        collect: int = 340,
        kind: str = "video",
    ):
        return {
            "found": True,
            "source": "fiber",
            "aweme_id": aid,
            "type": "live" if is_live else kind,
            "is_live": is_live,
            "url": f"https://www.douyin.com/{kind}/{aid}" if not is_live else "https://live.douyin.com/123",
            "author": author,
            "author_sec_uid": f"MS4wLjAB_{aid[-4:]}",
            "title": title,
            "duration": None if is_live else duration,
            "digg_count": digg,
            "comment_count": comment,
            "collect_count": collect,
            "share_count": 50,
            "is_liked": False,
            "is_collected": False,
            "follow_status": 0,
        }

    def test_parse_dwell_range_and_duration_normalization(self):
        # Default / empty / None
        self.assertEqual(dbrowse.parse_dwell_range(None), (1.8, 4.0))
        self.assertEqual(dbrowse.parse_dwell_range(""), (1.8, 4.0))
        self.assertEqual(dbrowse.parse_dwell_range("  "), (1.8, 4.0))

        # Standard ranges, single value, tilde, tuple, reversed swap
        self.assertEqual(dbrowse.parse_dwell_range("1.8,4.0"), (1.8, 4.0))
        self.assertEqual(dbrowse.parse_dwell_range(" 2.0 , 5.5 "), (2.0, 5.5))
        self.assertEqual(dbrowse.parse_dwell_range("2.5"), (2.5, 2.5))
        self.assertEqual(dbrowse.parse_dwell_range("1.5~3.5"), (1.5, 3.5))
        self.assertEqual(dbrowse.parse_dwell_range((1.2, 3.0)), (1.2, 3.0))
        self.assertEqual(dbrowse.parse_dwell_range("5.0,1.5"), (1.5, 5.0))

        # Safety clamping floor (0.5s) and ceiling (15.0s)
        self.assertEqual(dbrowse.parse_dwell_range("0.1,0.2"), (0.5, 0.5))
        self.assertEqual(dbrowse.parse_dwell_range("1.0,99.0"), (1.0, 15.0))

        # Malformed / negative / non-finite / bool inputs raise ValueError
        for bad in ("abc", "1,2,3", "-1,2", "1,-2", "nan,3", "inf,2", "1,", ",2", True):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                dbrowse.parse_dwell_range(bad)

        # parse_feed_item_snapshot normalizes duration from DOM seconds and Fiber duration_ms
        snap_dom = dbrowse.parse_feed_item_snapshot({
            "found": True,
            "aweme_id": "7000000000000000201",
            "duration": 23.456,
            "fiber": {"aweme_id": "7000000000000000201", "duration_ms": 23400, "author": "作者甲"},
        })
        self.assertEqual(snap_dom["duration"], 23.46)

        snap_ms = dbrowse.parse_feed_item_snapshot({
            "found": True,
            "aweme_id": "7000000000000000202",
            "duration": None,
            "fiber": {"aweme_id": "7000000000000000202", "duration_ms": 15230, "author": "作者乙"},
        })
        self.assertEqual(snap_ms["duration"], 15.23)

    def test_feed_browse_multi_step_dedupe_skip_live_heartbeat_and_park(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        pause_calls = []
        fake_cdp.pause_media = lambda: (pause_calls.append(1) or 0)

        item_live = self._make_feed_item("7000000000000000300", author="直播间主播", title="正在直播", is_live=True)
        item_1 = self._make_feed_item("7000000000000000301", author="作者1", title="第一条视频", duration=12.4, digg=501)
        item_2_dup = self._make_feed_item("7000000000000000301", author="作者1", title="第一条视频", duration=12.4, digg=501)
        item_2_live = self._make_feed_item("7000000000000000302", author="直播间2", title="点击进入直播间", is_live=True)
        item_2 = self._make_feed_item("7000000000000000303", author="作者2", title="第二条图文", kind="note", duration=None, digg=820)
        item_3 = self._make_feed_item("7000000000000000304", author="作者3", title="第三条视频", duration=45.0, digg=3300)

        # Item 1 starts on live room -> skipped -> item_1;
        # Next advance -> duplicate item_1 (skipped by dedupe) -> live room (skipped) -> item_2;
        # Next advance -> item_3.
        advance_seq = iter([
            (True, "key_ArrowDown", item_1),
            (True, "key_ArrowDown", item_2_dup),
            (True, "key_ArrowDown", item_2_live),
            (True, "key_ArrowDown", item_2),
            (True, "key_ArrowDown", item_3),
        ])
        advance_calls = []

        def fake_advance(_cdp, direction="next"):
            advance_calls.append(direction)
            return next(advance_seq)

        clk = _FakeClock(1000.0)
        budget = cdpmod.TaskBudget(timeout_s=90.0, heartbeat_s=5.0, clock=clk)
        sleep_calls = []

        def fake_sleep(sec):
            sleep_calls.append(sec)
            clk.advance(sec)

        ns = argparse.Namespace(
            source="recommend",
            next=0,
            prev=0,
            browse=3,
            dwell="1.8,3.2",
            timeout=90.0,
            heartbeat=5.0,
            skip_live=True,
            park=True,
            no_lock=True,
        )
        err_buf = io.StringIO()
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": fake_cdp.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}) as mock_park, \
             mock.patch.object(dbrowse, "read_active_feed_item", return_value=item_live), \
             mock.patch.object(dbrowse, "_advance_one_feed_item", side_effect=fake_advance), \
             mock.patch.object(dbrowse.time, "sleep", side_effect=fake_sleep), \
             contextlib.redirect_stderr(err_buf):
            res, code = dbrowse.run_feed(ns, budget=budget)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "browse")
        self.assertEqual(res["requested"], 3)
        self.assertEqual(res["returned"], 3)
        self.assertEqual([it["aweme_id"] for it in res["items"]], [
            "7000000000000000301",
            "7000000000000000303",
            "7000000000000000304",
        ])
        self.assertEqual(res["item"], res["items"][-1])
        self.assertEqual(res["skipped_lives"], 2)
        self.assertFalse(res["timed_out"])
        self.assertTrue(res["park"]["parked"])
        mock_park.assert_called_once()
        # Strictly sequential UI advancing (zero Network.enable / passive harvesting!)
        self.assertFalse(any(m == "Network.enable" for m, _ in fake_cdp.calls))
        self.assertEqual(advance_calls, ["next", "next", "next", "next", "next"])
        self.assertGreaterEqual(len(pause_calls), 4)
        # Verify compact item fields and randomized dwell bounds
        required_keys = {
            "aweme_id", "type", "url", "title", "author", "author_sec_uid",
            "duration", "digg_count", "comment_count", "collect_count", "is_live", "dwell_sec",
        }
        for it in res["items"]:
            self.assertTrue(required_keys.issubset(it.keys()))
            self.assertGreaterEqual(it["dwell_sec"], 1.8)
            self.assertLessEqual(it["dwell_sec"], 3.2)
            self.assertFalse(it["is_live"])
        # Heartbeat emitted to stderr per item
        stderr_out = err_buf.getvalue()
        self.assertIn("item=1/3", stderr_out)
        self.assertIn("item=2/3", stderr_out)
        self.assertIn("item=3/3", stderr_out)

    def test_feed_browse_timeout_graceful_stop_and_clamp(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        clk = _FakeClock(2000.0)
        # 7.0s budget with 2.0s cleanup buffer -> 5.25s effective deadline
        budget = cdpmod.TaskBudget(timeout_s=7.0, heartbeat_s=2.0, clock=clk)
        items_pool = [
            self._make_feed_item(f"700000000000000040{i}", author=f"作者{i}", title=f"视频{i}")
            for i in range(1, 15)
        ]
        idx = [0]

        def fake_advance(_cdp, direction="next"):
            idx[0] += 1
            return True, "key_ArrowDown", items_pool[idx[0]]

        def fake_sleep(sec):
            clk.advance(sec)

        # Request 25 -> must clamp to BROWSE_MAX_ITEMS (12) and stop gracefully on timeout
        ns = argparse.Namespace(
            source="recommend",
            browse=25,
            dwell="3.0,3.0",
            timeout=7.0,
            heartbeat=2.0,
            skip_live=True,
            park=False,
        )
        err_buf = io.StringIO()
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": fake_cdp.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse, "read_active_feed_item", return_value=items_pool[0]), \
             mock.patch.object(dbrowse, "_advance_one_feed_item", side_effect=fake_advance), \
             mock.patch.object(dbrowse.time, "sleep", side_effect=fake_sleep), \
             contextlib.redirect_stderr(err_buf):
            res, code = dbrowse.run_feed(ns, budget=budget)

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["requested"], 12)
        self.assertTrue(res["timed_out"])
        self.assertGreaterEqual(res["returned"], 1)
        self.assertLess(res["returned"], 12)
        self.assertIn("[douyin-ctl]", err_buf.getvalue())

    def test_feed_browse_safety_abort_returns_collected_items_and_parks(self):
        fake_cdp = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        item_1 = self._make_feed_item("7000000000000000501", author="首条作者", title="正常视频")
        item_2 = self._make_feed_item("7000000000000000502", author="次条作者", title="触发验证页")

        safety_seq = iter([
            {"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url},
            {"captcha_detected": True, "login_expired": False, "unavailable": False, "url": fake_cdp.url},
        ])
        ns = argparse.Namespace(
            source="recommend",
            browse=4,
            dwell="1.5,2.0",
            timeout=60.0,
            heartbeat=0.0,
            skip_live=True,
            park=True,
        )
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": fake_cdp.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", side_effect=lambda _c: next(safety_seq)), \
             mock.patch.object(dbrowse.cdpmod, "log_safety_pause") as mock_pause, \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park, \
             mock.patch.object(dbrowse, "read_active_feed_item", return_value=item_1), \
             mock.patch.object(dbrowse, "_advance_one_feed_item", return_value=(True, "key_ArrowDown", item_2)), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            res, code = dbrowse.run_feed(ns)

        self.assertEqual(code, cdpmod.EXIT_CAPTCHA_OR_AUTH)
        self.assertFalse(res["ok"])
        self.assertEqual(res["mode"], "browse")
        self.assertEqual(res["error"], "captcha_detected")
        self.assertEqual(res["returned"], 1)
        self.assertEqual([it["aweme_id"] for it in res["items"]], ["7000000000000000501"])
        self.assertEqual(res["item"]["aweme_id"], "7000000000000000501")
        self.assertTrue(res["park"]["parked"])
        mock_pause.assert_called_once()
        mock_park.assert_called_once()

        # Invalid --browse / --dwell fail fast with EXIT_INVALID_ARG
        res_bad_n, code_bad_n = dbrowse.run_feed(argparse.Namespace(source="recommend", browse=-2))
        self.assertEqual(code_bad_n, cdpmod.EXIT_INVALID_ARG)
        self.assertFalse(res_bad_n["ok"])

        res_bad_d, code_bad_d = dbrowse.run_feed(argparse.Namespace(source="recommend", browse=2, dwell="oops"))
        self.assertEqual(code_bad_d, cdpmod.EXIT_INVALID_ARG)
        self.assertFalse(res_bad_d["ok"])

    def test_parse_hotboard_payloads_pinned_ranked_trending_and_secondary_ignore(self):
        secondary_5_payload = {
            "url": "https://www.douyin.com/aweme/v1/web/hot/search/list/?main_billboard_count=5",
            "payload": {
                "status_code": 0,
                "data": {
                    "word_list": [
                        {"position": i, "word": f"精简热搜{i}", "hot_value": 100000 * i, "sentence_id": f"900{i}"}
                        for i in range(1, 6)
                    ],
                },
            },
        }
        full_payload = {
            "url": "https://www.douyin.com/aweme/v1/web/hot/search/list/?detail_list=1&source=6",
            "payload": {
                "status_code": 0,
                "data": {
                    "active_time": "2026-12-22 00:05:00",
                    "trending_desc": "实时上升热点",
                    "word_list": [
                        {
                            "is_n1": True,
                            "position": None,
                            "word_type": 14,
                            "word": "置顶头条主题",
                            "hot_value": 0,
                            "label": 0,
                            "sentence_id": "1000001",
                            "group_id": "7000000000000000600",
                            "video_count": 42,
                            "event_time": 1766330000,
                        },
                        {
                            "position": 1,
                            "word_type": 1,
                            "word": "人工智能新进展",
                            "hot_value": 11495830,
                            "view_count": 32000000,
                            "label": 3,
                            "sentence_id": "1000002",
                            "group_id": "7000000000000000601",
                            "video_count": 128,
                            "event_time": 1766330100,
                        },
                        {
                            "position": 2,
                            "word_type": 1,
                            "word": "航天发射成功",
                            "hot_value": 9820000,
                            "view_count": 19000000,
                            "label": 1,
                            "sentence_id": "1000003",
                            "group_id": "7000000000000000602",
                            "video_count": 64,
                            "event_time": 1766330200,
                        },
                        {
                            "position": 3,
                            "word_type": 1,
                            "word": "权威辟谣示例",
                            "hot_value": 7650000,
                            "view_count": 8500000,
                            "label": 9,
                            "sentence_id": "1000004",
                            "group_id": "7000000000000000603",
                            "video_count": 18,
                            "event_time": 1766330300,
                        },
                        {
                            "position": 4,
                            "word_type": 1,
                            "word": "冬季美食指南",
                            "hot_value": 6400000,
                            "label": 999,
                            "sentence_id": "1000005",
                            "group_id": "7000000000000000604",
                            "video_count": 25,
                            "event_time": 1766330400,
                        },
                        {
                            "position": 5,
                            "word_type": 1,
                            "word": "城市马拉松开跑",
                            "hot_value": 5100000,
                            "label": 4,
                            "sentence_id": "1000006",
                            "group_id": "7000000000000000605",
                            "video_count": 30,
                            "event_time": 1766330500,
                        },
                        {
                            "position": 6,
                            "word_type": 1,
                            "word": "科技展新品亮相",
                            "hot_value": 4200000,
                            "label": 5,
                            "sentence_id": "1000007",
                            "group_id": "7000000000000000606",
                            "video_count": 19,
                            "event_time": 1766330600,
                        },
                    ],
                    "trending_list": [
                        {
                            "word": "实时上升话题A",
                            "hot_value": 3100000,
                            "label": 1,
                            "word_type": 3,
                            "sentence_id": "2000001",
                            "group_id": "7000000000000000701",
                            "video_count": 12,
                            "event_time": 1766330700,
                        },
                    ],
                },
            },
        }

        # Regardless of payload arrival order, full detail_list=1 payload wins over secondary 5-item payload
        for order in ([secondary_5_payload, full_payload], [full_payload, secondary_5_payload]):
            parsed = dbrowse.parse_hotboard_payloads(order, limit=5, include_trending=True)
            self.assertEqual(parsed["active_time"], "2026-12-22 00:05:00")
            self.assertEqual(parsed["total_available"], 7)
            self.assertEqual(len(parsed["items"]), 5)

            # Pinned top item
            pinned = parsed["items"][0]
            self.assertTrue(pinned["is_pinned"])
            self.assertEqual(pinned["rank"], 0)
            self.assertEqual(pinned["word"], "置顶头条主题")
            self.assertEqual(pinned["sentence_id"], "1000001")
            self.assertIn("/hot/1000001/", pinned["url"])

            # Ranked items & label mapping
            r1 = parsed["items"][1]
            self.assertFalse(r1["is_pinned"])
            self.assertEqual(r1["rank"], 1)
            self.assertEqual(r1["hot_value"], 11495830)
            self.assertEqual(r1["view_count"], 32000000)
            self.assertEqual(r1["label"], 3)
            self.assertEqual(r1["label_text"], "热")
            self.assertEqual(r1["group_id"], "7000000000000000601")
            self.assertEqual(
                r1["url"],
                "https://www.douyin.com/hot/1000002/%E4%BA%BA%E5%B7%A5%E6%99%BA%E8%83%BD%E6%96%B0%E8%BF%9B%E5%B1%95",
            )

            self.assertEqual(parsed["items"][2]["label_text"], "新")
            self.assertEqual(parsed["items"][3]["label_text"], "辟谣")
            self.assertEqual(parsed["items"][4]["label_text"], "")  # unknown label safely empty

            # Trending list included
            self.assertEqual(len(parsed["trending"]), 1)
            self.assertEqual(parsed["trending"][0]["word"], "实时上升话题A")
            self.assertEqual(parsed["trending"][0]["rank"], 1)
            self.assertFalse(parsed["trending"][0]["is_pinned"])

        # include_trending=False omits trending entries
        parsed_no_trend = dbrowse.parse_hotboard_payloads([full_payload], limit=20, include_trending=False)
        self.assertEqual(parsed_no_trend["trending"], [])
        self.assertEqual(len(parsed_no_trend["items"]), 7)
        self.assertEqual(parsed_no_trend["items"][5]["label_text"], "爆")
        self.assertEqual(parsed_no_trend["items"][6]["label_text"], "首发")

    def test_hotboard_immediate_xhr_capture_and_regex(self):
        # Regex matches /aweme/v1/web/hot/search/list with/without trailing slash & query, rejects subpaths
        self.assertIsNotNone(dbrowse.HOT_SEARCH_LIST_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/hot/search/list/?detail_list=1&source=6"
        ))
        self.assertIsNotNone(dbrowse.HOT_SEARCH_LIST_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/hot/search/list?main_billboard_count=5"
        ))
        self.assertIsNone(dbrowse.HOT_SEARCH_LIST_URL_RE.search(
            "https://www.douyin.com/aweme/v1/web/hot/search/list/extra/"
        ))

        fake = _FakeCDPClient("https://www.douyin.com/hot")
        body_calls = []
        sample_json = json.dumps({
            "status_code": 0,
            "data": {
                "active_time": "2026-12-22 00:10:00",
                "word_list": [
                    {"position": i, "word": f"即时热榜{i}", "hot_value": 5000000 - i * 1000, "sentence_id": f"880{i}"}
                    for i in range(1, 13)
                ],
            },
        }, ensure_ascii=False)

        def fake_call(method, params=None, timeout=15.0):
            fake.calls.append((method, params))
            if method == "Network.getResponseBody":
                rid = (params or {}).get("requestId")
                body_calls.append(rid)
                if rid == "hot_1":
                    return {"body": sample_json, "base64Encoded": False}
            return {}

        fake.call = fake_call
        # Simulate hot XHR finishing BEFORE subsequent video segment events in the SAME event batch!
        fake.events = [
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "hot_1",
                    "response": {
                        "url": "https://www.douyin.com/aweme/v1/web/hot/search/list/?detail_list=1&source=6",
                        "status": 200,
                    },
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "hot_1"}},
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "vid_seg_1",
                    "response": {"url": "https://v26-web.douyinvod.com/seg1.mp4", "status": 200},
                },
            },
            {"method": "Network.loadingFinished", "params": {"requestId": "vid_seg_1"}},
        ]

        cap = dbrowse.HotboardNetworkCapture()
        n = cap.drain_and_fetch(fake)
        self.assertEqual(n, 1)
        self.assertEqual(body_calls, ["hot_1"])
        self.assertEqual(fake.events, [])
        self.assertTrue(cap.has_full_payload(min_items=10))
        self.assertEqual(len(cap.hot_records), 1)
        self.assertTrue(cap.hot_records[0]["is_detail"])

    def test_run_hotboard_xhr_primary_dom_fallback_safety_and_empty_diag(self):
        # 1. Primary XHR flow on https://www.douyin.com/hot (NEVER /discover)
        fake_cdp = _FakeCDPClient("about:blank")
        pause_count = [0]
        fake_cdp.pause_media = lambda: (pause_count.__setitem__(0, pause_count[0] + 1) or 0)
        clk = _FakeClock(3000.0)

        full_body = json.dumps({
            "status_code": 0,
            "data": {
                "active_time": "2026-12-22 00:15:00",
                "trending_desc": "实时上升热点",
                "word_list": [
                    {"is_n1": True, "position": None, "word_type": 14, "word": "置顶新闻", "hot_value": 0, "sentence_id": "30001"},
                    *[
                        {"position": i, "word": f"热榜话题{i}", "hot_value": 9000000 - i * 10000, "label": 3 if i == 1 else 1, "sentence_id": f"300{i + 1}"}
                        for i in range(1, 15)
                    ],
                ],
                "trending_list": [
                    {"word": "上升黑马", "hot_value": 2100000, "label": 1, "sentence_id": "40001"},
                ],
            },
        }, ensure_ascii=False)

        orig_call = fake_cdp.call
        def cdp_call_xhr(method, params=None, timeout=15.0):
            if method == "Network.getResponseBody" and (params or {}).get("requestId") == "req_hot_full":
                return {"body": full_body, "base64Encoded": False}
            return orig_call(method, params=params, timeout=timeout)

        fake_cdp.call = cdp_call_xhr
        pumped = [0]
        def fake_pump_xhr(duration=0.15):
            clk.advance(duration)
            pumped[0] += 1
            if pumped[0] == 1:
                fake_cdp.events.extend([
                    {
                        "method": "Network.responseReceived",
                        "params": {
                            "requestId": "req_hot_full",
                            "response": {
                                "url": "https://www.douyin.com/aweme/v1/web/hot/search/list/?detail_list=1&source=6",
                                "status": 200,
                            },
                        },
                    },
                    {"method": "Network.loadingFinished", "params": {"requestId": "req_hot_full"}},
                ])

        fake_cdp.pump_events = fake_pump_xhr
        ns = argparse.Namespace(limit=5, include_trending=True, no_park=False, timeout=25.0, heartbeat=5.0)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": dbrowse.HOTBOARD_URL}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True, "chat_refocused": True}) as mock_park:
            res, code = dbrowse.run_hotboard(ns, budget=cdpmod.TaskBudget(timeout_s=25.0, heartbeat_s=5.0, clock=clk))

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "xhr")
        self.assertEqual(res["url"], "https://www.douyin.com/hot")
        self.assertEqual(res["count"], 5)
        self.assertEqual(res["total_available"], 15)
        self.assertTrue(res["items"][0]["is_pinned"])
        self.assertEqual(res["items"][0]["rank"], 0)
        self.assertEqual(res["items"][1]["rank"], 1)
        self.assertEqual(res["items"][1]["label_text"], "热")
        self.assertEqual(len(res["trending"]), 1)
        self.assertEqual(res["trending"][0]["word"], "上升黑马")
        self.assertIn(("Network.enable", cdpmod.NETWORK_ENABLE_PARAMS), fake_cdp.calls)
        self.assertIn(("Page.navigate", {"url": "https://www.douyin.com/hot"}), fake_cdp.calls)
        self.assertGreaterEqual(pause_count[0], 2)
        self.assertTrue(res["park"]["parked"])
        mock_park.assert_called_once()

        # 2. DOM fallback when XHR is unavailable/evicted
        fake_cdp_dom = _FakeCDPClient("https://www.douyin.com/hot")
        clk_dom = _FakeClock(4000.0)
        fake_cdp_dom.pump_events = lambda duration=0.15: clk_dom.advance(2.0)
        def eval_dom(expr, **kw):
            if expr.strip() == "location.href":
                return "https://www.douyin.com/hot"
            if expr.strip().endswith(".length"):
                return 3
            return [
                {"dom_index": 0, "href": "/hot/50001/%E7%BD%AE%E9%A1%B6%E5%A4%B4%E6%9D%A1", "text": "置顶头条", "row_text": "置顶 置顶头条"},
                {"dom_index": 1, "href": "/hot/50002/%E7%83%AD%E6%90%9C%E7%AC%AC%E4%B8%80", "text": "热搜第一", "row_text": "1 热搜第一 1200.5万热度"},
                {"dom_index": 2, "href": "/hot/50003/%E7%83%AD%E6%90%9C%E7%AC%AC%E4%BA%8C", "text": "热搜第二", "row_text": "2 热搜第二 980万热度"},
            ]
        fake_cdp_dom.eval_js = eval_dom

        ns_dom = argparse.Namespace(limit=10, include_trending=False, no_park=False, timeout=25.0, heartbeat=0.0)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp_dom), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": dbrowse.HOTBOARD_URL}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park_dom:
            res_dom, code_dom = dbrowse.run_hotboard(ns_dom, budget=cdpmod.TaskBudget(timeout_s=25.0, heartbeat_s=0.0, clock=clk_dom))

        self.assertEqual(code_dom, cdpmod.EXIT_OK)
        self.assertTrue(res_dom["ok"])
        self.assertEqual(res_dom["source"], "dom")
        self.assertEqual(res_dom["count"], 3)
        self.assertTrue(res_dom["items"][0]["is_pinned"])
        self.assertEqual(res_dom["items"][0]["rank"], 0)
        self.assertEqual(res_dom["items"][0]["word"], "置顶头条")
        self.assertEqual(res_dom["items"][1]["rank"], 1)
        self.assertEqual(res_dom["items"][1]["word"], "热搜第一")
        self.assertEqual(res_dom["items"][1]["hot_value"], 12005000)
        self.assertEqual(res_dom["items"][1]["sentence_id"], "50002")
        mock_park_dom.assert_called_once()

        # 3. Safety abort -> EXIT_CAPTCHA_OR_AUTH (3) + log_safety_pause + park
        fake_cdp_cap = _FakeCDPClient("https://www.douyin.com/hot")
        clk_cap = _FakeClock(5000.0)
        fake_cdp_cap.pump_events = lambda duration=0.15: clk_cap.advance(10.0)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp_cap), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": True, "login_expired": False, "unavailable": False, "url": dbrowse.HOTBOARD_URL}), \
             mock.patch.object(dbrowse.cdpmod, "log_safety_pause") as mock_hot_pause, \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park_cap:
            res_cap, code_cap = dbrowse.run_hotboard(ns_dom, budget=cdpmod.TaskBudget(timeout_s=10.0, heartbeat_s=0.0, clock=clk_cap))
        self.assertEqual(code_cap, cdpmod.EXIT_CAPTCHA_OR_AUTH)
        self.assertFalse(res_cap["ok"])
        self.assertEqual(res_cap["error"], "captcha_detected")
        mock_hot_pause.assert_called_once()
        mock_park_cap.assert_called_once()

        # 4. Empty XHR + empty DOM -> capture_failure_diag + EXIT_FAILED_DEFINITE (4) + park
        fake_cdp_empty = _FakeCDPClient("https://www.douyin.com/hot")
        clk_empty = _FakeClock(6000.0)
        fake_cdp_empty.pump_events = lambda duration=0.15: clk_empty.advance(10.0)
        fake_cdp_empty.eval_js = lambda expr, **kw: ("https://www.douyin.com/hot" if expr.strip() == "location.href" else ([] if "raw_links" in expr or "out = []" in expr else 0))
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp_empty), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": dbrowse.HOTBOARD_URL}), \
             mock.patch.object(dbrowse.cdpmod, "capture_failure_diag", return_value={"diag_screenshot": "/tmp/diag_hotboard_empty.jpg", "diag_bytes": 4321, "diag_hint": {}}) as mock_diag, \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat", return_value={"parked": True}) as mock_park_empty:
            res_empty, code_empty = dbrowse.run_hotboard(ns_dom, budget=cdpmod.TaskBudget(timeout_s=10.0, heartbeat_s=0.0, clock=clk_empty))
        self.assertEqual(code_empty, cdpmod.EXIT_FAILED_DEFINITE)
        self.assertFalse(res_empty["ok"])
        self.assertEqual(res_empty["error"], "hotboard_items_empty")
        self.assertEqual(res_empty["diag_screenshot"], "/tmp/diag_hotboard_empty.jpg")
        mock_diag.assert_called_once()
        mock_park_empty.assert_called_once()

    def test_hotboard_waits_for_detail_payload_after_secondary_and_honors_no_park(self):
        fake_cdp = _FakeCDPClient("about:blank")
        clk = _FakeClock(7000.0)
        secondary_body = json.dumps({
            "status_code": 0,
            "data": {
                "word_list": [
                    {"position": i, "word": f"精简热榜{i}", "hot_value": 1000 * i, "sentence_id": f"610{i}"}
                    for i in range(1, 6)
                ]
            },
        }, ensure_ascii=False)
        full_body = json.dumps({
            "status_code": 0,
            "data": {
                "active_time": "2026-12-22 00:20:00",
                "word_list": [
                    {"position": i, "word": f"完整热榜{i}", "hot_value": 8000000 - i * 1000, "sentence_id": f"620{i}"}
                    for i in range(1, 16)
                ],
            },
        }, ensure_ascii=False)
        full_b64 = dbrowse.base64.b64encode(full_body.encode("utf-8")).decode("ascii")

        orig_call = fake_cdp.call
        def cdp_call(method, params=None, timeout=15.0):
            if method == "Network.getResponseBody":
                rid = (params or {}).get("requestId")
                if rid == "sec_5":
                    return {"body": secondary_body, "base64Encoded": False}
                if rid == "full_15":
                    return {"body": full_b64, "base64Encoded": True}
            return orig_call(method, params=params, timeout=timeout)

        fake_cdp.call = cdp_call
        tick = [0]
        def fake_pump(duration=0.15):
            clk.advance(duration)
            tick[0] += 1
            if tick[0] == 1:
                fake_cdp.events.extend([
                    {
                        "method": "Network.responseReceived",
                        "params": {
                            "requestId": "sec_5",
                            "response": {
                                "url": "https://www.douyin.com/aweme/v1/web/hot/search/list/?main_billboard_count=5",
                                "status": 200,
                            },
                        },
                    },
                    {"method": "Network.loadingFinished", "params": {"requestId": "sec_5"}},
                ])
            elif tick[0] == 2:
                fake_cdp.events.extend([
                    {
                        "method": "Network.responseReceived",
                        "params": {
                            "requestId": "full_15",
                            "response": {
                                "url": "https://www.douyin.com/aweme/v1/web/hot/search/list/?detail_list=1&source=6",
                                "status": 200,
                            },
                        },
                    },
                    {"method": "Network.loadingFinished", "params": {"requestId": "full_15"}},
                ])

        fake_cdp.pump_events = fake_pump
        ns = argparse.Namespace(limit=3, include_trending=False, no_park=True, timeout=25.0, heartbeat=0.0)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": "about:blank", "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": dbrowse.HOTBOARD_URL}), \
             mock.patch.object(dbrowse.cdpmod, "park_work_and_refocus_chat") as mock_park:
            res, code = dbrowse.run_hotboard(ns, budget=cdpmod.TaskBudget(timeout_s=25.0, heartbeat_s=0.0, clock=clk))

        self.assertEqual(code, cdpmod.EXIT_OK)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "xhr")
        self.assertEqual(res["total_available"], 15)
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["items"][0]["word"], "完整热榜1")
        self.assertTrue(res["park"]["skipped"])
        mock_park.assert_not_called()

    def test_feed_legacy_mode_and_no_skip_live_browse(self):
        # 1. Legacy single-item feed (--browse omitted / 0) preserves exact legacy response keys
        fake_cdp = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        item_a = self._make_feed_item("7000000000000000801", author="老接口作者", title="老接口视频")
        item_b = self._make_feed_item("7000000000000000802", author="下一条作者", title="下一条视频")
        ns_legacy = argparse.Namespace(source="recommend", next=1, prev=0, skip_live=True, park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": fake_cdp.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp.url}), \
             mock.patch.object(dbrowse.cdpmod, "human_pause", return_value=0.0), \
             mock.patch.object(dbrowse, "read_active_feed_item", return_value=item_a), \
             mock.patch.object(dbrowse, "_advance_one_feed_item", return_value=(True, "key_ArrowDown", item_b)):
            res_l, code_l = dbrowse.run_feed(ns_legacy)
        self.assertEqual(code_l, cdpmod.EXIT_OK)
        self.assertTrue(res_l["ok"])
        self.assertNotIn("mode", res_l)
        self.assertEqual(res_l["item"]["aweme_id"], "7000000000000000802")
        self.assertEqual(len(res_l["moves"]), 1)

        # 2. Browse mode with --no-skip-live retains live item cleanly
        fake_cdp2 = _FakeCDPClient("https://www.douyin.com/?recommend=1")
        item_live = self._make_feed_item("7000000000000000803", author="直播博主", title="正在直播", is_live=True)
        ns_live = argparse.Namespace(source="recommend", browse=1, dwell="1.0,1.5", timeout=30.0, heartbeat=0.0, skip_live=False, park=False)
        with mock.patch.object(dbrowse.cdpmod, "get_work_tab", return_value={"id": "W1", "url": fake_cdp2.url, "webSocketDebuggerUrl": "ws://mock"}), \
             mock.patch.object(dbrowse.cdpmod, "CDPClient", return_value=fake_cdp2), \
             mock.patch.object(dbrowse.cdpmod, "check_safety", return_value={"captcha_detected": False, "login_expired": False, "unavailable": False, "url": fake_cdp2.url}), \
             mock.patch.object(dbrowse, "read_active_feed_item", return_value=item_live), \
             mock.patch.object(dbrowse.time, "sleep", return_value=None):
            res_lv, code_lv = dbrowse.run_feed(ns_live)
        self.assertEqual(code_lv, cdpmod.EXIT_OK)
        self.assertEqual(res_lv["returned"], 1)
        self.assertTrue(res_lv["items"][0]["is_live"])
        self.assertEqual(res_lv["items"][0]["type"], "live")
        self.assertEqual(res_lv["skipped_lives"], 0)

    def test_notifications_at_real_schema_user_info_and_schema_url_cid(self):
        """Regression: real Douyin type=45 ('at') puts sender in at.user_info and comment cid in schema_url."""
        payloads = [{
            "status_code": 0,
            "notice_list_v2": [
                {
                    "nid": 7000000000000000900,
                    "nid_str": "7000000000000000900",
                    "type": 45,
                    "create_time": 1700020001,
                    "has_read": False,
                    "at": {
                        "content": "@测试接收者",
                        "title": "",
                        "schema_url": "aweme://aweme/detail/7000000000000000901?cid=7000000000000000902",
                        "sub_type": 2,
                        "label_text": "朋友",
                        "user_info": {
                            "uid": "1000000001",
                            "nickname": "测试艾特好友",
                            "sec_uid": "MS4wLjAB_at_friend",
                            "unique_id": "",
                            "short_id": "88001234",
                            "follow_status": 2,
                            "follower_status": 1,
                        },
                        "reply_comment": {"reply_comment": None},
                        "level1_comment": {"reply_comment": None},
                        "aweme": {
                            "aweme_id": "7000000000000000901",
                            "media_type": 2,
                        },
                    },
                    "general_notice": {
                        "content": "@测试接收者",
                        "schema_url": "aweme://aweme/detail/7000000000000000901?cid=7000000000000000902",
                    },
                },
                {
                    "nid_str": "7000000000000000910",
                    "type": 45,
                    "create_time": 1700020002,
                    "has_read": True,
                    "at": {
                        "content": "作品里提到了你",
                        "sub_type": 1,
                        "user_info": {
                            "nickname": "测试作品艾特者",
                            "sec_uid": "MS4wLjAB_at_work",
                            "unique_id": "work_at_handle",
                            "follow_status": 1,
                            "follower_status": 0,
                        },
                    },
                    "general_notice": {
                        "schema_url": "aweme://aweme/detail/7000000000000000911",
                    },
                },
            ],
        }]

        res = dbrowse.extract_notifications_from_payloads(payloads, category="at", limit=10)
        self.assertEqual(len(res["items"]), 2)

        it0 = res["items"][0]
        self.assertEqual(it0["type"], "at")
        self.assertEqual(it0["subtype"], "at_mention")
        self.assertEqual(it0["action_label"], "在评论中@了你")
        self.assertEqual(it0["relation_label"], "朋友")
        self.assertEqual(it0["from_user"]["nickname"], "测试艾特好友")
        self.assertEqual(it0["from_user"]["sec_uid"], "MS4wLjAB_at_friend")
        self.assertEqual(it0["from_user"]["unique_id"], "88001234")
        self.assertEqual(it0["cid"], "7000000000000000902")
        self.assertEqual(it0["aweme_id"], "7000000000000000901")
        self.assertEqual(it0["work_url"], "https://www.douyin.com/note/7000000000000000901")
        self.assertEqual(it0["content"], "@测试接收者")
        self.assertTrue(it0["is_unread"])

        # Online-status enrichment now matches because from_user.nickname is populated!
        dbrowse.enrich_notifications_with_online_status(res["items"], {"测试艾特好友": "刚刚在线"})
        self.assertEqual(it0["online_status"], "刚刚在线")

        it1 = res["items"][1]
        self.assertEqual(it1["action_label"], "在作品中@了你")
        self.assertEqual(it1["from_user"]["nickname"], "测试作品艾特者")
        self.assertEqual(it1["from_user"]["unique_id"], "work_at_handle")
        self.assertEqual(it1["aweme_id"], "7000000000000000911")
        self.assertEqual(it1["work_url"], "https://www.douyin.com/video/7000000000000000911")
        self.assertEqual(it1["cid"], "")
        self.assertEqual(it1["relation_label"], "已关注")

    def test_match_notice_card_for_comment_by_cid_and_author_fallback(self):
        """Regression: notification card selector matches exact cid first and (aweme_id, author) fallback safely."""
        cards = [
            {
                "nid": "n_1",
                "aweme_id": "7000000000000000950",
                "cids": ["7000000000000000951"],
                "author": "测试好友甲",
                "x": 1084.0,
                "y": 147.0,
            },
            {
                "nid": "n_2",
                "aweme_id": "7000000000000000960",
                "cids": ["7000000000000000961"],
                "author": "测试好友乙",
                "x": 1084.0,
                "y": 233.0,
            },
            {
                "nid": "n_like_work",
                "aweme_id": "7000000000000000950",
                "cids": [],
                "author": "测试好友丙",
                "x": 1084.0,
                "y": 310.0,
            },
        ]
        # 1. Exact cid match
        hit1 = dbrowse._match_notice_card_for_comment(
            cards, aweme_id="7000000000000000950", target_cid="7000000000000000951"
        )
        self.assertIsNotNone(hit1)
        self.assertEqual(hit1["nid"], "n_1")

        # 2. Mismatched aweme_id rejects cid hit
        miss_aid = dbrowse._match_notice_card_for_comment(
            cards, aweme_id="7000000000000000999", target_cid="7000000000000000951"
        )
        self.assertIsNone(miss_aid)

        # 3. Author fallback matches same aweme_id only when card carries a comment cid
        hit_author = dbrowse._match_notice_card_for_comment(
            cards, aweme_id="7000000000000000950", author_hint="测试好友甲"
        )
        self.assertIsNotNone(hit_author)
        self.assertEqual(hit_author["nid"], "n_1")

        # 4. Work-only like notice (empty cids) must NOT match author fallback
        miss_like = dbrowse._match_notice_card_for_comment(
            cards, aweme_id="7000000000000000950", author_hint="测试好友丙"
        )
        self.assertIsNone(miss_like)


if __name__ == "__main__":
    unittest.main()
