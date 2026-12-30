import asyncio
import json
import unittest
from dataclasses import replace

import httpx

from harness.config import Config
from harness.contracts import ModelError
from harness.models import OpenAICompatibleModel, parse_reply


def response(content="done", *, tools=None, finish="stop"):
    message = {"role": "assistant", "content": content}
    if tools is not None:
        message["tool_calls"] = tools
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": {"total_tokens": 7}}


class ModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = Config(provider="openai_compatible", model="test-model", base_url="https://api.openai.com/v1")

    async def test_request_contract_and_parse(self):
        async def handler(request):
            self.assertEqual(str(request.url), "https://api.openai.com/v1/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "test-model")
            self.assertEqual(payload["max_tokens"], 4096)
            self.assertFalse(payload["stream"])
            self.assertNotIn("max_completion_tokens", payload)
            return httpx.Response(200, json=response())
        model = OpenAICompatibleModel(self.config, "test-key", httpx.MockTransport(handler))
        reply = await model.complete([{"role": "user", "content": "hello"}], [])
        self.assertEqual(reply.content, "done")
        self.assertEqual(reply.usage, {"total_tokens": 7})

    async def test_output_chars_measure_visible_message_not_unforwarded_reasoning(self):
        payload = response('{"covered_group_seq":1,"items":[]}')
        payload["choices"][0]["message"]["reasoning_content"] = "private internal reasoning " * 1000
        async def handler(request):
            return httpx.Response(200, json=payload)
        model = OpenAICompatibleModel(self.config, "test-key", httpx.MockTransport(handler))
        reply = await model.complete([], [])
        self.assertEqual(reply.content, payload["choices"][0]["message"]["content"])
        self.assertNotIn("reasoning_content", reply.message())
        self.assertEqual(reply.usage, {"total_tokens": 7})
        with self.assertRaisesRegex(ModelError, "model_output_limit"):
            parse_reply(response("x" * (self.config.max_output_chars + 1)), self.config)

    async def test_http_error_classification_no_raw_body(self):
        for status, retryable in ((401, False), (400, False), (429, True), (503, True), (302, False)):
            async def handler(request, status=status):
                return httpx.Response(status, text="sensitive-provider-body-and-key")
            model = OpenAICompatibleModel(self.config, "test-key", httpx.MockTransport(handler))
            with self.assertRaises(ModelError) as caught:
                await model.complete([], [])
            self.assertEqual(caught.exception.retryable, retryable)
            self.assertEqual(str(caught.exception), f"model_http_{status}")

    async def test_tool_free_request_omits_tools_and_tool_choice(self):
        async def handler(request):
            payload = json.loads(request.content)
            self.assertNotIn("tools", payload)
            self.assertNotIn("tool_choice", payload)
            return httpx.Response(200, json=response("final answer"))
        model = OpenAICompatibleModel(self.config, "test-key", httpx.MockTransport(handler))
        self.assertEqual((await model.complete([{"role": "user", "content": "answer"}], [])).content,
                         "final answer")

    async def test_transport_timeout_is_retryable(self):
        async def handler(request):
            raise httpx.ReadTimeout("potential secret", request=request)
        model = OpenAICompatibleModel(self.config, "test-key", httpx.MockTransport(handler))
        with self.assertRaises(ModelError) as caught:
            await model.complete([], [])
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(str(caught.exception), "model_request_timeout")

    async def test_response_byte_limit(self):
        async def handler(request):
            return httpx.Response(200, content=b"x" * 1001)
        model = OpenAICompatibleModel(replace(self.config, max_response_bytes=1000),
                                      "test-key", httpx.MockTransport(handler))
        with self.assertRaises(ModelError) as caught:
            await model.complete([], [])
        self.assertEqual(str(caught.exception), "model_response_byte_limit")

    async def test_invalid_json(self):
        async def handler(request):
            return httpx.Response(200, content=b"not json")
        model = OpenAICompatibleModel(self.config, "test-key", httpx.MockTransport(handler))
        with self.assertRaises(ModelError) as caught:
            await model.complete([], [])
        self.assertEqual(str(caught.exception), "model_invalid_json")

    def test_invalid_response_shapes(self):
        for payload in ({}, [], {"choices": []}, response(content="", finish="length"), response(content="")):
            with self.assertRaises(ModelError):
                parse_reply(payload, self.config)

    def test_truncated_response_preserves_safe_diagnostics_without_accepting_tools(self):
        payload = response(None, tools=[{"invalid": "partial-tool"}], finish="length")
        payload["usage"] = {"prompt_tokens": 12, "completion_tokens": 1024,
                            "total_tokens": 1036, "provider_secret": "never-record", "raw": {"private": True}}
        with self.assertRaises(ModelError) as caught:
            parse_reply(payload, self.config)
        error = caught.exception
        self.assertEqual(error.code, "model_completion_token_limit")
        self.assertEqual(error.finish_reason, "length")
        self.assertEqual(error.usage, {"prompt_tokens": 12, "completion_tokens": 1024, "total_tokens": 1036})
        self.assertFalse(error.retryable)

    def test_content_filter_and_other_finish_reasons_are_distinct(self):
        for finish, code, diagnostic in (("content_filter", "model_content_filtered", "content_filter"),
                                         ("private-provider-detail", "model_incomplete_response", "unknown")):
            with self.assertRaises(ModelError) as caught:
                parse_reply(response(finish=finish), self.config)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(caught.exception.finish_reason, diagnostic)
            self.assertFalse(caught.exception.retryable)

    def test_tool_calls_parse_and_limits(self):
        tool = {"id": "call1", "type": "function", "function": {
            "name": "add_integers", "arguments": '{"a":47,"b":58}'}}
        reply = parse_reply(response(None, tools=[tool], finish="tool_calls"), self.config)
        self.assertEqual(reply.tool_calls[0].name, "add_integers")
        with self.assertRaises(ModelError):
            parse_reply(response(None, tools=[tool, tool], finish="tool_calls"), self.config)
        with self.assertRaises(ModelError):
            parse_reply(response(None, tools=[tool] * 5, finish="tool_calls"), self.config)


if __name__ == "__main__":
    unittest.main()
