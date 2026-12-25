"""
Copyright (C) 2024 Michael Piazza

This file is part of Smart Notes.

Smart Notes is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

Smart Notes is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with Smart Notes.  If not, see <https://www.gnu.org/licenses/>.
"""

from typing import Literal, TypedDict, Union

GenerationSource = Literal["card_generation", "prompt_test", "custom_field"]


# Where in Anki a generation runs: the editor in the Add dialog or on a saved note,
# Generate in the Browser, when notes are added, during review, the editor's custom
# prompt, or the field editor's prompt tester.
GenerationSurface = Literal[
    "editor_add",
    "editor_edit",
    "browser_batch",
    "add_time",
    "review_time",
    "custom_field",
    "prompt_test",
    "tutor",
]


class GenerationTarget(TypedDict, total=False):
    # The field generated into, left out when the result goes nowhere yet
    field: str
    # From StoredGeneration, with the content_store flag on
    generation_id: str
    deck: str


class StoredGeneration(TypedDict):
    """What the server files a kept result under, sent only with the content_store
    flag on: an ID to report its outcome by, and the card's full deck name."""

    generation_id: str
    deck: str


class GenerationExtra(GenerationTarget):
    generation_source: GenerationSource
    surface: GenerationSurface


def generation_extra(
    surface: GenerationSurface,
    field: Union[str, None] = None,
    stored: Union[StoredGeneration, None] = None,
) -> GenerationExtra:
    """The request's `extra`. generation_source is derived from the surface and
    still sent, since servers and analytics from before surface read it."""
    source: GenerationSource = "card_generation"
    if surface == "custom_field" or surface == "prompt_test":
        source = surface
    extra: GenerationExtra = {"generation_source": source, "surface": surface}
    if field:
        extra["field"] = field
    if stored:
        extra["generation_id"] = stored["generation_id"]
        extra["deck"] = stored["deck"]
    return extra


TTSProviders = Literal["openai", "elevenLabs", "google", "azure", "voicevox"]
ChatProviders = Literal["auto", "openai", "anthropic", "google"]
# Only Auto reads the reasoning level: off (or the older low) is Standard, high is
# High, and max is Max.
ChatReasoningLevel = Literal["off", "low", "high", "max"]

OpenAIModels = Literal[
    "gpt-6.1-sol",
    "gpt-6-luna",
    "gpt-6.1-terra",
]
AutoModels = Literal["auto"]
AnthropicModels = Literal["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
GeminiModels = Literal["gemini-4-argon", "gemini-3.5-flash-lite", "gemini-3.8-flash"]
ChatModels = Union[AutoModels, OpenAIModels, AnthropicModels, GeminiModels]

# Order that the models are displayed in the UI.
auto_chat_models: list[ChatModels] = ["auto"]

openai_chat_models: list[ChatModels] = [
    "gpt-6-luna",
    "gpt-6.1-terra",
    "gpt-6.1-sol",
]

anthropic_chat_models: list[ChatModels] = [
    "claude-haiku-5-5",
    "claude-sonnet-5-5",
    "claude-opus-5-5",
]

gemini_chat_models: list[ChatModels] = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-argon",
]

provider_model_map: dict[ChatProviders, list[ChatModels]] = {
    "auto": auto_chat_models,
    "openai": openai_chat_models,
    "anthropic": anthropic_chat_models,
    "google": gemini_chat_models,
}


legacy_openai_chat_models: list[str] = [
    "gpt-5-chat-latest",
    "gpt-5",
    "gpt-5-mini",
    "gpt-4o",
    "gpt-4-turbo",
    "gpt-4",
    "o3-mini",
    "o1-mini",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4.1-nano",
    "o3",
    "o4-mini",
]

OpenAITTSModels = Literal["tts-1", "gpt-4o-mini-tts"]
ElevenTTSModels = Literal[
    "eleven_multilingual_v2",
    "eleven_v3",
    "eleven_flash_v2_5",
]
GoogleModels = Literal["standard", "wavenet", "neural", "chirp"]
AzureModels = Literal["standard", "neural", "neuralhd"]
VoiceVoxModels = Literal["voicevox"]
TTSModels = Union[
    OpenAITTSModels, ElevenTTSModels, GoogleModels, AzureModels, VoiceVoxModels
]

OpenAIVoices = Literal[
    "alloy",
    "ash",
    "coral",
    "echo",
    "fable",
    "nova",
    "onyx",
    "sage",
    "shimmer",
]

ElevenVoices = Literal["male-1", "male-2", "female-1", "female-2"]

SmartFieldType = Literal["chat", "tts", "image"]

AutoImageModels = Literal["auto", "auto-high", "auto-max"]
ReplicateImageModels = Literal["z-image-turbo"]
RunwareImageModels = Literal["flux-3-image-klein"]
GoogleImageModels = Literal["nano-banana-2-lite", "nano-banana-2.1"]
OpenAIImageModels = Literal[
    "gpt-image-2.5-flare-low",
    "gpt-image-2.5-flare-medium",
    "gpt-image-2.5-sunburst-low",
    "gpt-image-2.5-sunburst-medium",
]
ImageModels = Union[
    AutoImageModels,
    ReplicateImageModels,
    RunwareImageModels,
    GoogleImageModels,
    OpenAIImageModels,
]

# Auto is resolved to one underlying image model on the server, by its quality level:
# Standard, High or Max.
ImageProviders = Literal["auto", "replicate", "runware", "google", "openai"]
ImageStyle = Literal["none", "realistic", "cartoon"]

auto_image_models: list[ImageModels] = ["auto", "auto-high", "auto-max"]

openai_image_models: list[ImageModels] = [
    "gpt-image-2.5-flare-low",
    "gpt-image-2.5-flare-medium",
    "gpt-image-2.5-sunburst-low",
    "gpt-image-2.5-sunburst-medium",
]

google_image_models: list[ImageModels] = ["nano-banana-2-lite", "nano-banana-2.1"]

replicate_image_models: list[ImageModels] = ["z-image-turbo"]

runware_image_models: list[ImageModels] = ["flux-3-image-klein"]

image_provider_model_map: dict[ImageProviders, list[ImageModels]] = {
    "auto": auto_image_models,
    "openai": openai_image_models,
    "google": google_image_models,
    "replicate": replicate_image_models,
    "runware": runware_image_models,
}

# Ordered from cheapest to most expensive.
all_image_models: list[ImageModels] = [
    *auto_image_models,
    "flux-3-image-klein",
    "z-image-turbo",
    "gpt-image-2.5-flare-low",
    "gpt-image-2.5-sunburst-low",
    "gpt-image-2.5-flare-medium",
    "gpt-image-2.5-sunburst-medium",
    "nano-banana-2-lite",
    "nano-banana-2.1",
]

image_model_to_provider: dict[ImageModels, ImageProviders] = {
    "auto": "auto",
    "auto-high": "auto",
    "auto-max": "auto",
    "flux-3-image-klein": "runware",
    "z-image-turbo": "replicate",
    "nano-banana-2-lite": "google",
    "nano-banana-2.1": "google",
    "gpt-image-2.5-flare-low": "openai",
    "gpt-image-2.5-flare-medium": "openai",
    "gpt-image-2.5-sunburst-low": "openai",
    "gpt-image-2.5-sunburst-medium": "openai",
}
