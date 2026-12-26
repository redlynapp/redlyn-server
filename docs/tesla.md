# Tesla odometer

Redlyn can read your Tesla's odometer, so a month closes with the real number. It only reads. It never wakes the car, and there's no code in the server that could send it a command.

You need your own app at [developer.tesla.com](https://developer.tesla.com), and a server that's reachable on a public domain. This works in North America.

## Turn it on

1. In your Tesla developer app, set the allowed origin to your address, like `https://redlyn.example.com`, and the return address to `https://redlyn.example.com/api/tesla/callback`. Give it the vehicle information permission (`vehicle_device_data`). Redlyn asks for that one, plus `openid` and `offline_access` to stay signed in.
2. Make a key that locks the saved Tesla sign-in:

   ```sh
   python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```

3. Put all three in `.env`:

   ```dotenv
   TESLA_CLIENT_ID=your-client-id
   TESLA_CLIENT_SECRET=your-client-secret
   TESLA_TOKEN_KEY=the-key-you-just-made
   ```

4. Restart, then tell Tesla about your domain once:

   ```sh
   docker compose up -d --force-recreate redlyn
   docker compose exec redlyn python -m redlyn.tesla.registration keygen
   curl https://redlyn.example.com/.well-known/appspecific/com.tesla.3p.public-key.pem
   docker compose exec redlyn python -m redlyn.tesla.registration register
   docker compose exec redlyn python -m redlyn.tesla.registration check
   ```

   The `curl` line has to print a public key. If it doesn't, let `/.well-known/` through your proxy.

5. In Redlyn, open **Settings**, then **Connections**, and connect your Tesla.
6. Redlyn matches it to the garage car with the same VIN. If there isn't one, pick or add the car there. Nothing is read until it's matched.

## When it reads

- About 90 seconds after a drive syncs, while the car is still awake.
- When you tap **Read odometer now**, once a minute at most.
- Once a day in the evening, if the car happens to be awake.

`TESLA_DAILY_CALL_LIMIT` and `TESLA_DAILY_BUDGET_CENTS` cap what a day can cost for each account. A full reading takes two requests, one to see if the car is awake and one for its data. Redlyn counts them at $0.002 each, so $0.004.

Tesla sends back more than the odometer. Redlyn keeps the odometer, battery level, charging state and time, and drops the rest.

## Keep the keys

Keep `TESLA_TOKEN_KEY` somewhere apart from your backups. If you lose it, connect the car again. The key pair from step 4 is in `/data/tesla`, so your normal backup already has it. If you make a new pair, register again.

Disconnecting in Redlyn deletes the saved sign-in, then gives you Tesla's own page to remove its permission.
