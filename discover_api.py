import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

captured = []

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        async def handle_response(response):
            url = response.url
            if any(kw in url for kw in ["api", "teeitup", "teetime", "course", "book"]):
                try:
                    body = await response.json()
                except Exception:
                    body = None
                captured.append({
                    "method": response.request.method,
                    "url": url,
                    "status": response.status,
                    "content_type": response.headers.get("content-type", ""),
                    "body_preview": json.dumps(body, indent=2)[:2000] if body else None,
                    "request_headers": dict(response.request.headers),
                })

        page.on("response", handle_response)

        print("Loading CommonGround booking page...")
        await page.goto("https://commonground-golf-course.book.teeitup.com/", wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(15000)

        print(f"\nCaptured {len(captured)} relevant requests:\n")
        for i, req in enumerate(captured):
            print(f"--- Request {i+1} ---")
            print(f"  {req['method']} {req['url']}")
            print(f"  Status: {req['status']}")
            print(f"  Content-Type: {req['content_type']}")
            if req['body_preview']:
                print(f"  Body preview:\n{req['body_preview'][:1500]}")
            print()

        output_path = Path(__file__).resolve().parent / "api_discovery.json"
        with open(output_path, "w") as f:
            json.dump(captured, f, indent=2, default=str)
        print(f"Full results saved to {output_path}")

        await browser.close()

asyncio.run(main())
