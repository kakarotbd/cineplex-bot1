import asyncio
from playwright.async_api import async_playwright

async def run():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        
        print("🌍 Opening Star Cineplex...")
        await page.goto("https://ticket.cineplexbd.com/home")
        
        print("\n" + "="*50)
        print("🛑 ACTION REQUIRED:")
        print("1. Look at the browser window that just opened.")
        print("2. Log in to your Star Cineplex account manually.")
        print("3. Once you are fully logged in, come back to this terminal and press ENTER.")
        print("="*50 + "\n")
        
        input("Press ENTER here after you are logged in... ")
        
        await context.storage_state(path="login.json")
        print("✅ Fresh login.json saved successfully!")
        
        await browser.close()

if __name__ == "__main__":
    asyncio.run(run())
