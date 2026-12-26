# Public widget detector configuration

Set `WIDGET_DETECTOR_URL` on every Open WebUI worker to the base URL of an approved detector service, such as `http://127.0.0.1:8765/v1`. The service must listen on a literal loopback address in the worker's network namespace. Set `WIDGET_DETECTOR_TOKEN` if it requires bearer authentication. Restart the workers after changing these settings. The widget's answer model and OpenAI or Ollama chat connection settings do not register detectors.

For a container deployment, pass these settings into the Open WebUI container's environment. A detector on the host's loopback interface is only reachable when the worker shares that network namespace.

The service must implement the following JSON POST endpoints under its base URL and return HTTP 200 with `Content-Type: application/json` for a valid result.

| Endpoint | Request | Response |
| --- | --- | --- |
| `/moderation` | `{"text":"..."}` | `{"decision":"clear"}`, `{"decision":"ambiguous"}`, or `{"decision":"block"}` |
| `/injection` | `{"windows":["first window","second window"]}` | `{"flags":[false,true]}`. Classify every window independently and return one boolean per window in request order. |
| `/sensitive-data` | `{"text":"..."}` | `{"sensitive":true}` for data that must be withheld, otherwise `{"sensitive":false}`. |
| `/scope` | `{"allowed_topics":["law"],"allowed_jurisdictions":["SY"],"text":"...","previous_scope":null,"is_answer":false}` | `{"topic":"law","jurisdictions":["SY"],"needs_clarification":false}`. Use null when the topic is unknown. Report out-of-scope labels when known so policy can reject them. |

Scope fields for unrestricted topics or jurisdictions are null. Prior scope, when present, contains only `topic` and `jurisdictions`. The worker redacts recognized email addresses and international telephone numbers from scope input. The backend applies the widget's policy to the returned labels.

The detector service must keep sensitive-data scanning local. That check runs before moderation, injection, or scope can receive answer or evidence text. Use approved detectors with measured Arabic and English accuracy and latency. If the local service delegates any checks to a provider, its text handling and any usage charges need deployment approval and metering. The worker integration does not install detector models or authorize hosted forwarding.

`WIDGET_DETECTOR_TIMEOUT_SECONDS` defaults to 3 seconds and accepts a positive value up to 15. It covers the full set of checks for one assessment, including any connection waits. Injection windows are sent in one request. The worker refuses redirects and does not use environment proxies for detector requests.

After restarting, look for the worker log confirming detector registration. This confirms configuration was loaded. To verify connectivity and valid responses, send a synthetic widget message and check the visitor input and answer release paths. Also verify evidence ingestion and scoped messages if enabled. Worker logs distinguish connection failures, provider timeouts, HTTP errors, malformed replies, and an exhausted assessment deadline without logging text or credentials. Missing settings or a required detector failure keep the affected operation blocked.
