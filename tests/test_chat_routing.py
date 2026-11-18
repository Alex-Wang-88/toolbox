# -*- coding: utf-8 -*-
"""纯聊天守卫与路由降级的行为测试（全程 mock chat_gpu，不依赖 Ollama）。

背景（2026-11-18）：「你好，用一句话介绍你能做什么」曾被 0.8B Router 误路由成
plan_video 建成片任务。守卫要求：能力介绍就地回复且**不碰 Router**；任务类
请求不受守卫影响，仍走模型路由。
"""
import sys
import unittest
from unittest import mock
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = str(PROJECT_ROOT / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import chat_agent
import chat_gpu


def route_with_offline_router(text, attachments=None):
    """Router 离线时路由：守卫命中的消息就地回复，其余走规则降级。"""
    with mock.patch.object(chat_gpu, "health", return_value={"router_ready": False}), \
         mock.patch.object(chat_gpu, "chat_stream") as stream:
        routed = chat_agent.route(text, attachments or [])
    return routed, stream


class SmalltalkGuardTests(unittest.TestCase):
    def test_capability_question_short_circuits_before_model(self):
        """能力问题必须就地回复，且一个 Router 调用都不能发生。"""
        cases = [
            "你好,用一句话介绍你能做什么",   # 原误判用例
            "你能做什么",
            "你能干啥",
            "你是谁",
            "你有什么功能",
            "介绍一下你能做什么",
        ]
        for text in cases:
            with mock.patch.object(chat_gpu, "health") as health, \
                 mock.patch.object(chat_gpu, "chat_stream") as stream:
                routed = chat_agent.route(text, [])
            self.assertEqual(routed["tool"], "chat", text)
            self.assertTrue(routed["reply"], text)
            self.assertEqual(routed["warnings"], [], text)
            health.assert_not_called()
            stream.assert_not_called()

    def test_capability_reply_lists_tools(self):
        routed, _ = route_with_offline_router("你能做什么")
        self.assertIn("一句话成片", routed["reply"])
        self.assertIn("语音合成", routed["reply"])

    def test_greeting_thanks_and_bye(self):
        for text, expect in [("你好", "你好！"), ("在吗", "你好！"), ("哈喽~", "你好！"),
                             ("谢谢啦", "不客气"), ("多谢", "不客气"), ("再见", "再见"),
                             ("拜拜~", "再见"), ("晚安。", "再见")]:
            routed, _ = route_with_offline_router(text)
            self.assertEqual(routed["tool"], "chat", text)
            self.assertIn(expect, routed["reply"], text)

    def test_task_requests_reach_router_unchanged(self):
        """任务类请求不得被守卫拦截：要走到 Router 并返回工具调用。"""
        with mock.patch.object(chat_gpu, "health", return_value={"router_ready": True}), \
             mock.patch.object(chat_gpu, "chat_stream",
                               return_value={"content": '{"tool": "plan_video", "params": {"theme": "张仲景"}}'}):
            routed = chat_agent.route("用一句话介绍张仲景", [])
        self.assertEqual(routed["tool"], "plan_video")
        self.assertEqual(routed["params"].get("theme"), "张仲景")

    def test_task_like_phrasing_is_not_smalltalk(self):
        """含任务动词的请求即使带「介绍/能做什么」字样也不该被守卫吞掉。"""
        for text in ("帮我做一个介绍张仲景的视频", "生成一张猫的图片", "帮我做一段介绍武汉的音频"):
            routed, _ = route_with_offline_router(text)
            self.assertNotEqual(routed["tool"], "chat", text)

    def test_attachments_bypass_guard(self):
        """带附件的消息即使只说「你好」也交给路由降级，不就地寒暄。"""
        routed, _ = route_with_offline_router("你好", [{"file": "a.mp3", "name": "a.mp3"}])
        self.assertNotEqual(routed["tool"], "chat")

    def test_overlong_text_skips_guard(self):
        """超长输入视为正经需求，直接进路由降级。"""
        text = "你好，" + "这是一段很长的需求描述。" * 15  # > 120 字
        routed, _ = route_with_offline_router(text)
        self.assertNotEqual(routed["tool"], "chat")


class ExecuteChatToolTests(unittest.TestCase):
    def test_execute_chat_returns_reply_without_task(self):
        session = {"id": "conv_test"}
        outcome = chat_agent.execute("chat", {"text": "你好！"}, session, [])
        self.assertEqual(outcome["kind"], "reply")
        self.assertEqual(outcome["text"], "你好！")
        self.assertNotIn("task_id", outcome)


class FabricationGateTests(unittest.TestCase):
    """防编造闸门：0.8B 在裸意图下会捏造参数直接建任务（2026-11-19 实测）。"""

    def test_theme_supported_by_text(self):
        f = chat_agent._theme_supported_by_text
        # 字面抽取 / 短主题 / 带标点空格的原话
        self.assertTrue(f("张仲景", "用一句话介绍张仲景"))
        self.assertTrue(f("火锅", "做个视频介绍火锅"))
        self.assertTrue(f("个人成长", "我想做一个关于个人成长的视频"))
        # 编造：原话里找不到任何相邻双字
        self.assertFalse(f("个人成长", "帮我做个视频"))
        self.assertFalse(f("大唐盛世", "做个关于唐朝的视频"))  # 概括式改写也拦
        # 空主题不支持
        self.assertFalse(f("", "帮我做个视频"))

    def test_fabricated_theme_becomes_clarify_not_task(self):
        """「帮我做个视频」+ 编造主题 → 必须追问，绝不能带主题建任务。"""
        fake_route = {"content": '{"tool": "plan_video", "params": {"theme": "个人成长"}}'}
        with mock.patch.object(chat_gpu, "health", return_value={"router_ready": True}), \
             mock.patch.object(chat_gpu, "chat_stream", return_value=fake_route):
            routed = chat_agent.route("帮我做个视频", [])
        self.assertEqual(routed["tool"], "clarify")
        self.assertIn("主题", routed["params"]["question"])
        self.assertTrue(routed["warnings"])

    def test_legit_theme_passes_gate(self):
        fake_route = {"content": '{"tool": "plan_video", "params": {"theme": "张仲景"}}'}
        with mock.patch.object(chat_gpu, "health", return_value={"router_ready": True}), \
             mock.patch.object(chat_gpu, "chat_stream", return_value=fake_route):
            routed = chat_agent.route("用一句话介绍张仲景", [])
        self.assertEqual(routed["tool"], "plan_video")
        self.assertEqual(routed["params"].get("theme"), "张仲景")

    def test_collect_files_drops_nonexistent_paths(self):
        import os
        import tempfile
        real = os.path.join(tempfile.gettempdir(), "chat_gate_real.wav")
        with open(real, "wb") as handle:
            handle.write(b"x")
        try:
            kept = chat_agent._collect_files(
                {"files": ["幽灵音频.mp3", real]}, [])
            self.assertEqual(kept, [real])
        finally:
            os.remove(real)

    def test_audio_convert_with_fabricated_file_prompts_not_submits(self):
        """幻觉文件名过滤后走「还需要你提供文件」分支，不产生任务。"""
        session = {"id": "conv_test"}
        outcome = chat_agent.execute(
            "audio_convert", {"files": ["幽灵.mp3"], "format": "mp3"}, session, [])
        self.assertEqual(outcome["kind"], "reply")
        self.assertIn("文件", outcome["text"])
        self.assertNotIn("task_id", outcome)


if __name__ == "__main__":
    unittest.main()
