# Family Kitchen

Your family orders food on their phones. You see every order as a ticket on the kitchen iPad or Mac and cook it the way they want.

It's one file, `kitchen.py`, and it only needs Python, which every Mac has. Everything stays on your home Wi-Fi: no internet, no accounts, no app.

## Start

1. Put `kitchen.py` in your Downloads folder.
2. Open the Terminal app and run:

   ```bash
   python3 ~/Downloads/kitchen.py
   ```

   If the Mac offers to install the "command line developer tools", accept. They are free from Apple and include Python. Then run the line again.
   If macOS asks whether Python may accept incoming connections, click **Allow**, otherwise phones can't connect.
3. On the Mac, open <http://localhost:8080/kitchen>.
4. **Food:** add what is really in the freezer, fridge and cupboard. "Limit portions" makes a food disappear after the last portion.
5. **Menu:** add dishes and tap what each one uses, e.g. Kimchi fried rice uses Kimchi, Rice and Eggs. A dish is only shown when all of its ingredients are on offer.
6. **Family and phones:** everyone scans the QR code. The address for the iPad is there too.

## The family's phone

- Pick a dish, or build your own plate from the fridge and cupboard.
- Choose how it is cooked, how spicy, the portion size and when: as soon as possible, together with everyone, or at a set time.
- "Always" (allergies, things you never eat) is saved once and appears in a red box on every ticket.
- "Same for me" copies someone else's order.
- The phone shows the progress (Sent, Cooking, Ready) and a green "Your food is ready!" banner.
- A DE/EN button switches the language. It starts in the phone's own language.

## The kitchen

- Tickets: **Start cooking**, then **Ready**, then **Served**. "Step back" undoes a step. "Can't make it" cancels the order, can tell them why, and puts the portions back.
- "Still to cook" adds up everything you still have to cook.
- **Bell:** tap it on once per session, because browsers only allow sound after a tap. While it's on, the screen also stays awake where the browser supports that.
- **Kitchen is open / closed:** while it's closed, nobody can order.
- **Print** prints a single ticket. On the Family tab you can also print the QR code for the fridge door.

## Good to know

- Keep the Mac open and the Terminal window running. Closing the lid stops orders until you open it again.
- On the iPad, set Auto-Lock to "Never" while you cook.
- Anyone on your Wi-Fi can open both pages. There is no password.
- Food, dishes, family and today's orders are saved in `kitchen_data.json` next to `kitchen.py`. Finished orders disappear after 12 hours, and numbering starts again at No. 1 once the board is empty.
- If port 8080 is busy: `python3 kitchen.py --port 8081`.

Fonts: Barlow and Barlow Condensed by Jeremy Tribby, SIL Open Font License 1.1.
