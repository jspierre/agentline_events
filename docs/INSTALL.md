# Installing a gateway

The gateway connects a ChatGPT assistant to a real phone number: it receives texts and calls through
AgentLine, keeps the contacts and the rules about who may hear what, and lets the assistant text and call
for its owner. One server can run several gateways, one per owner, each on its own website.

The install is one command. It asks for everything it needs, in order, and you can stop at any point:
running it again carries on where it stopped.

## Before you start

Have these ready. The installer asks about the first three before it changes anything.

1. **The website**, created in your server or website control panel: a domain or subdomain (for example
   `julian.example.com`) pointing at this server, with HTTPS working (a certificate). Put this app's files in
   the site's folder, `/var/www/<site>/html`:

       sudo git clone https://github.com/jspierre/agentline_events.git /var/www/<site>/html
       sudo chown -R www-data:www-data /var/www/<site>/html

2. **An AgentLine account with money on it** (https://agentline.cloud). Add funds to the wallet, or choose a
   plan, *before* you start: the free trial can't buy a phone number. A number costs about $3 every 30 days
   from the wallet (plans include numbers); calls and texts are paid from the same balance.

3. **The AgentLine API key**: in AgentLine's dashboard, under API keys.

4. **The owner's details**: first and full name, email address, time zone, mobile number, and the area code
   they'd like for the phone number. Also names for the chat assistant (in ChatGPT) and the phone voice.

5. **The owner's phone with an authenticator app** (Google Authenticator, Microsoft Authenticator,
   1Password, Authy, ...) for the admin login's two-step code.

6. **A ChatGPT plan that allows custom connectors**, to link the assistant at the end.

Root access to the server, and MySQL admin access (`/root/.my.cnf`, or the installer asks for a MySQL admin
login and doesn't keep it).

## Install

    cd /var/www/<site>/html
    sudo deploy/install.sh

What happens:

1. The checklist above, with three questions. Answer "no" and it tells you what to do first, then stops.
2. It works out the gateway's name from the site (`julian.example.com` gives `julian-gateway`), picks a free
   local port, and asks you to confirm. It asks whether to connect the website to the gateway now (yes,
   unless you have a reason not to).
3. The server pieces, with no questions: packages, a system user, the database, the Python environment, the
   services, a login-attempt jail. A few minutes.
4. The guided setup, 8 steps:
   1. **Names and time zone.**
   2. **Settings from another gateway** on this server, if there is one: its general settings (call rules,
      quiet hours, limits) and its email server details. Never its contacts, private details, scheduling
      instructions or history.
   3. **Email**: the mail server (skip it if you like; it can be filled in later in the admin panel), and the
      owner's email address, where call messages, approvals and alerts go.
   4. **Admin login**: a login name and password, then a QR code to scan with the authenticator app. Type the
      6-digit code to check it. Then the owner's mobile number (optional), so the gateway recognizes the
      owner's own texts and calls.
   5. **AgentLine**: paste the API key (not shown on screen). It checks the key and the balance, creates the
      agent (the phone voice), then asks for an area code and **asks before buying** the number. If that area
      code has no numbers, try a nearby one. If the account can't pay for a number yet, it stops and tells you
      to add money; run it again afterwards.
   6. **Connect AgentLine to the gateway**: sets the webhook and sends a signed test event.
   7. **Phone greeting**: shows what callers will hear and publishes the built-in phone script with the new
      names.
   8. **What to do next**: the ChatGPT steps below, also saved to `/var/lib/<instance>/setup-summary.txt`.
      If email is set up, it offers to email them, with the suggested instructions for the assistant, to the
      owner's email address, so they don't have to be copied from the terminal.

If it stops (no money yet, no key at hand, Ctrl-C), everything so far is kept. Carry on with:

    sudo deploy/setup.sh

## After the install

1. **Sign in** at `https://<site>/admin` with the login, password and authenticator code. Every option is
   under Settings.
2. **Connect ChatGPT.** In ChatGPT's settings, under connectors or apps, add a custom connector with the URL
   `https://<site>/mcp` and OAuth authentication; sign in with the admin login when ChatGPT asks. Then, in a
   chat, ask the assistant to subscribe to `sms.received`, `call.question`, `call.completed` and
   `call.outgoing`, and approve each one.
3. **Add to the assistant's instructions** in ChatGPT (your own wording is fine):
   - Before offering appointment times to anyone, call `get_scheduling_rules` and follow what it says.
   - For a quick question to a business (hours, a price, whether something is in stock), use `place_call`
     with `question`; no names are given. Use `check_call` if you haven't heard back.
4. **Test it**: text the new number from your phone. A new number waits for approval (an email, or
   Approvals in the admin panel); approve it and the assistant gets the text. Then call the number.
5. **Web filters**: ask your filter vendor (for example ForcePoint) to categorize the new site as a business
   site, so it isn't blocked as new or unknown.

## Upgrading

    sudo deploy/upgrade.sh

Backs up the database, pulls the latest code, updates the Python packages, restarts the services and checks
they answer. Database changes apply themselves on restart. The site's `.htaccess` is kept.

## Removing a gateway

    sudo deploy/uninstall.sh

Writes a final backup first, then removes everything the install put on the server. It offers to delete the
AgentLine webhook, and separately to **release the phone number** and **delete the agent**. Both are
permanent, so each needs you to type `yes`; keep the number if it will be used again (it is billed every 30
days until released). The website itself (its settings, certificate and folder) stays in your server or
website control panel, and the ChatGPT connector is removed in ChatGPT.

## How much a gateway uses

About 120 MB of memory (up to about 240 MB at busy moments), about 1% of one CPU core, and under 100 MB of
disk plus a database that grows slowly with history. Phone calls and voice run at AgentLine, not on the
server. Memory is the limit to watch when adding gateways to one server.
