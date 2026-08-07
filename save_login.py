from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)

    context = browser.new_context()

    page = context.new_page()

    page.goto("https://ticket.cineplexbd.com/home")

    print("\nLogin manually in the browser.")
    print("After you are fully logged in, return here and press ENTER.\n")

    input()

    context.storage_state(path="login.json")

    print("✅ login.json saved successfully!")

    browser.close()