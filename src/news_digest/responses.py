"""Official-SDK, tool-free Responses inference with bounded repair and fallback."""

import asyncio

import httpx
import openai
from pydantic import ValidationError

from .ports import ModelError, ModelResult
from .settings import LlmSettings, read_secret


class ResponsesModel:
    def __init__(self, settings: LlmSettings, *, transport=None):
        self.settings, self.transport = settings, transport
        self.calls = 0

    def _reserve(self):
        if self.calls >= self.settings.max_calls_per_run:
            raise ModelError("model request budget exhausted")
        self.calls += 1

    async def call_json(
        self, *, user_prompt, system_prompt, model_cls, run_id, timeout_seconds, tools
    ):
        del run_id  # Correlation is local; do not disclose private run identifiers.
        if tools != "" or timeout_seconds <= 0:
            raise ModelError("digest inference requires a positive deadline and disabled tools")
        try:
            async with asyncio.timeout(timeout_seconds):
                return await self._call(user_prompt, system_prompt, model_cls)
        except TimeoutError:
            raise ModelError("model deadline exhausted") from None

    async def _call(self, user_prompt, system_prompt, model_cls):
        auth_failure = False
        for index, endpoint in enumerate(self.settings.endpoints):
            try:
                key = read_secret(endpoint.api_key_file)
            except (OSError, ValueError):
                raise ModelError("model credential file is invalid") from None
            async with httpx.AsyncClient(
                transport=self.transport, follow_redirects=False, trust_env=False
            ) as http:
                async with openai.AsyncOpenAI(
                    api_key=key,
                    base_url=endpoint.base_url,
                    http_client=http,
                    max_retries=0,
                    timeout=self.settings.request_timeout_seconds,
                ) as client:
                    for attempt in range(2):
                        self._reserve()
                        try:
                            response = await client.responses.parse(
                                model=endpoint.model,
                                input=[
                                    {"role": "system", "content": system_prompt},
                                    {
                                        "role": "user",
                                        "content": user_prompt
                                        + (
                                            "\nReturn one valid JSON object matching the supplied schema."
                                            if attempt
                                            else ""
                                        ),
                                    },
                                ],
                                text_format=model_cls,
                                tools=[],
                                tool_choice="none",
                                store=False,
                                max_output_tokens=self.settings.max_output_tokens,
                            )
                        except (ValidationError, ValueError):
                            if attempt == 0:
                                continue  # One schema repair, with no raw response echoed.
                            raise ModelError("model schema repair exhausted") from None
                        except openai.AuthenticationError:
                            auth_failure = True
                            break
                        except (openai.APIConnectionError, openai.APITimeoutError):
                            break
                        except openai.APIStatusError as error:
                            if error.status_code == 429 or error.status_code >= 500:
                                break
                            raise ModelError("model endpoint rejected the request") from None
                        except openai.OpenAIError:
                            raise ModelError("model response is invalid or incomplete") from None
                        if (
                            response.status != "completed"
                            or response.output_parsed is None
                            or any(
                                item.type not in {"message", "reasoning"}
                                for item in response.output
                            )
                        ):
                            raise ModelError("model refused or returned incomplete output")
                        return ModelResult(
                            response.output_parsed, "openai-responses:" + str(index + 1)
                        )
        raise ModelError("configured model endpoints unavailable", auth_failure=auth_failure)
