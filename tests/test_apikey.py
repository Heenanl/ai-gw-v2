"""
Test script for the APIM Gateway with subscription key auth (authMode = 'apikey')

Get the key with:
    az rest --method post --url "https://management.azure.com/subscriptions/<SUB>/resourceGroups/<RG>/providers/Microsoft.ApiManagement/service/<APIM>/subscriptions/ai-gateway-apikey/listSecrets?api-version=2023-09-01-preview" --query primaryKey -o tsv
"""
import os
import sys
from pathlib import Path
from dotenv import load_dotenv
from openai import AzureOpenAI, OpenAI

load_dotenv(Path(__file__).parent / ".env")

# Configuration
APIM_ENDPOINT = os.getenv("APIM_ENDPOINT", "https://<apim-name>.azure-api.net")
APIM_API_KEY = os.getenv("APIM_API_KEY")
API_VERSION = os.getenv("API_VERSION", "2024-12-01-preview")
MODEL_NAME = os.getenv("MODEL_NAME", "gpt-5-mini")
EMBEDDINGS_DEPLOYMENT_NAME = os.getenv("EMBEDDINGS_DEPLOYMENT_NAME", "text-embedding-3-small")


def azure_client():
    # AzureOpenAI sends api_key in the api-key header, which APIM reads as the subscription key
    return AzureOpenAI(azure_endpoint=APIM_ENDPOINT, api_version=API_VERSION, api_key=APIM_API_KEY)


def v1_client():
    # OpenAI sends api_key as a bearer token, so pass the subscription key in the api-key header too
    return OpenAI(base_url=f"{APIM_ENDPOINT}/v1", api_key=APIM_API_KEY, default_headers={"api-key": APIM_API_KEY})


def test_azure_openai_chat():
    """Chat completion using the Azure OpenAI native format"""
    try:
        response = azure_client().chat.completions.create(
            model=MODEL_NAME,
            messages=[{"role": "user", "content": "Say hello in five words."}],
            max_completion_tokens=2000,
        )
        print("✓ Azure OpenAI chat completion successful!")
        print(f"  Response: {response.choices[0].message.content}")
        print(f"  Total tokens: {response.usage.total_tokens}")
        return True
    except Exception as e:
        print(f"✗ Azure OpenAI chat completion failed: {e}")
        return False


def test_v1_chat():
    """Chat completion using the OpenAI v1 format"""
    try:
        response = v1_client().chat.completions.create(
            model=MODEL_NAME,
            messages=[{"role": "user", "content": "What is Azure API Management, in one sentence?"}],
            max_completion_tokens=2000,
        )
        print("✓ OpenAI v1 chat completion successful!")
        print(f"  Response: {response.choices[0].message.content}")
        print(f"  Total tokens: {response.usage.total_tokens}")
        return True
    except Exception as e:
        print(f"✗ OpenAI v1 chat completion failed: {e}")
        return False


def test_v1_streaming():
    """Streaming chat completion using the OpenAI v1 format"""
    try:
        stream = v1_client().chat.completions.create(
            model=MODEL_NAME,
            messages=[{"role": "user", "content": "Count from 1 to 5."}],
            max_completion_tokens=2000,
            stream=True,
        )
        content = "".join(
            chunk.choices[0].delta.content or "" for chunk in stream if chunk.choices
        )
        print("✓ OpenAI v1 streaming successful!")
        print(f"  Response: {content}")
        return True
    except Exception as e:
        print(f"✗ OpenAI v1 streaming failed: {e}")
        return False


def test_embeddings():
    """Embeddings using the Azure OpenAI native format"""
    try:
        response = azure_client().embeddings.create(model=EMBEDDINGS_DEPLOYMENT_NAME, input="Hello AI Gateway")
        print("✓ Embeddings successful!")
        print(f"  Dimensions: {len(response.data[0].embedding)}")
        return True
    except Exception as e:
        print(f"✗ Embeddings failed: {e}")
        return False


def test_models():
    """Model discovery using the OpenAI v1 format"""
    try:
        models = [m.id for m in v1_client().models.list()]
        print(f"✓ Models list successful: {models}")
        return True
    except Exception as e:
        print(f"✗ Models list failed: {e}")
        return False


def test_missing_key_rejected():
    """Requests without a subscription key must be rejected"""
    client = OpenAI(base_url=f"{APIM_ENDPOINT}/v1", api_key="none")
    try:
        client.chat.completions.create(model=MODEL_NAME, messages=[{"role": "user", "content": "hi"}])
        print("✗ Request without a key was accepted")
        return False
    except Exception as e:
        print(f"✓ Request without a key rejected: {type(e).__name__}")
        return True


if __name__ == "__main__":
    if not APIM_API_KEY:
        sys.exit("Set APIM_API_KEY (see the docstring at the top of this file)")

    print(f"Endpoint: {APIM_ENDPOINT}\n")
    results = [
        test_azure_openai_chat(),
        test_v1_chat(),
        test_v1_streaming(),
        test_embeddings(),
        test_models(),
        test_missing_key_rejected(),
    ]
    print(f"\n{sum(results)}/{len(results)} tests passed")
    sys.exit(0 if all(results) else 1)
