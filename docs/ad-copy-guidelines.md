# Ad text guidelines

Ads reach people who don't follow Tudelü and may never have heard of it. Studio writes and checks the ad text for Facebook, Instagram, LinkedIn, X, TikTok and Pinterest. For Google Search, Microsoft Search, YouTube, ChatGPT and Reddit, you write the ad in that platform's console. The same rules apply to both.

## Rules for every ad

- **Facts.** Every statement about a product comes from that product's approved facts. The hard lines in `MARKETING_LATITUDE` (`social/providers.py`) apply everywhere:
  - prices, offers and testimonials only as approved;
  - numbers only from the facts;
  - no guarantees;
  - no invented customers, projects or locations;
  - no feature the facts rule out;
  - none of the facts sheet's banned phrases.
- **Say what it is early.** Name Tudelü and the product in the first line or the headline, so a stranger knows what the ad is for.
- **One product per ad.** Use the matching product page as the landing page. Split products into separate ads or ad groups.
- **One next step** that fits the landing page, such as seeing how it works, exploring the options or talking to Tudelü about a project. Never urgency: no "act now" or "limited time".
- **No hashtags or links in the text.** The ad carries the line's tracked link. Use the line's tracking URL (see [setup](ad-platform-setup.md#register-and-verify-a-line)) as the final URL, so qualified leads are credited to that line.
- **Plain and specific.** Avoid stock ad phrases such as "elevate your space", "transform your space", "game-changer" and "look no further".

## Ads Studio writes

Each network's limits and guidance are in `config/platforms.yaml`: `ad_max_length`, `ad_preview_length`, `ad_headline_length` and `ad_guidance`. Studio's ad writer receives the guidance; organic captions don't. An experiment's copy direction or an approved playbook change takes priority over the guidance.

| Platform | Who's reading | Text | Headline |
| --- | --- | --- | --- |
| Facebook | Homeowners and business owners, on phones, between friends' posts | Friendly and concrete: a scene or question, the product, one reason to click. Hook within 125 characters | Up to 40 characters: the product and what it's for, like a link title |
| Instagram | People who look before they read | A short caption to the picture: one observation tied to the product, hook in the first line | Same as Facebook |
| LinkedIn | Architects, designers, contractors, developers and facility teams | The project decision or problem first, then the product and a fact that matters to someone specifying it. No emoji or exclamation marks. Hook, Tudelü and the product within 150 characters | None |
| X | People scanning quickly | One or two sentences someone could react to, up to 256 characters (the link follows) | None |
| TikTok | People watching the video | A creator-style caption, up to 100 characters. The video tells the story | None |
| Pinterest | People planning a future project and saving ideas | The idea and where it fits, in words they would search for. Calm, never urgent | Up to 100 characters: a descriptive name for the idea, not a slogan |

## Ads you write in each platform's console

### Google Search and Microsoft Search

Responsive search ads take up to 15 headlines of 30 characters (at least 3), up to 4 descriptions of 90 characters (at least 2) and two display-path fields of 15 characters.

- **Group by product.** Make one ad group per product, with keywords for that product. Use the same words in the headlines.
- **Make each line stand alone.** The platform mixes headlines and descriptions in any order, so each has to make sense on its own and next to any other. Don't repeat an idea.
- **Headline mix.** About:
  - four with the product name people search for, such as "Retractable Partition Walls";
  - two with Tudelü and the product;
  - four with benefits from approved facts;
  - two with a use case the facts support;
  - one or two next steps, such as "Talk to Us About Your Project".
- **Descriptions.** Each gives one approved benefit, what it means for the project, and the next step.
- **Pinning.** Pin a headline to a position only when it must always show, because pinning cuts the combinations the platform can test.
- **Paths and extensions.** Use product words in the paths, such as `partition-walls/commercial`. Add sitelinks to related product pages and a callout or two from approved facts.
- **Microsoft.** Import the Google campaign with **Import from Google Ads**, check the imported text, then register it as its own line.

### YouTube

The video carries the message.
- **Text fields.** Skippable in-stream ads have a headline of about 15 characters and a button of about 10, such as "Learn more". Demand Gen campaigns have longer fields. Check the limits in Google Ads.
- **The first five seconds.** Before Skip appears, show the product clearly, name Tudelü and the product on screen or out loud, and give the one reason to keep watching. Choose a Studio video whose opening shows the product.
- **Muted viewers.** Many watch without sound. If the video has no spoken line, add the product name as on-screen text.
- **The ending.** Close on the next step and the website.
- **Which video.** Use the 16:9 Studio video (the LinkedIn or X version) for ads before and during videos, and the vertical version for Shorts. Upload it to Tudelü's YouTube channel, public or unlisted.

### ChatGPT

Ads appear beside answers in a conversation, labelled as sponsored. The reader is researching, so be useful and factual.

- **Fields.** A title of up to 50 characters (16 to 24 recommended), a description of up to 100 (32 to 48 recommended) and the **Learn more** button.
- **Title.** Name the product and the situation it fits, for example "Retractable walls for flexible rooms".
- **Description.** One approved fact and the next step.
- **No implied endorsement.** Never suggest that ChatGPT or OpenAI recommends Tudelü. Don't imitate an answer, as in "The best option is…".
- **Image.** One square image (at least 640×640, up to 1200×1200), or 4 to 6 square images. Use the square Studio image (the Facebook, LinkedIn or X version).

### Reddit

- **Fields.** A headline of up to 300 characters. Keep it under about 100 so it isn't cut off on phones.
- **Voice.** Write like a knowledgeable member of the community, not a brand: plain, specific and candid. "We make…" is fine. Superlatives, strings of emoji and clickbait get called out.
- **Lead.** Start with the practical problem people discuss, such as covering a patio or splitting an open office. Then give the product and one approved fact.
- **Comments.** If comments are on, someone at Tudelü should answer them within a day. Otherwise turn comments off.
- **Media.** Use the 4:5 Studio image (the Instagram version) or a 16:9 video.

## Media

Reuse Studio's reviewed media: it has already passed the fact, rights and content checks, and using the same pictures on every network keeps the optimizer's comparison between networks fair.

| Platform | Studio media |
| --- | --- |
| Google and Microsoft Search | None needed. For an optional image extension, use the square image |
| YouTube | 16:9 video (LinkedIn or X version). Vertical video for Shorts |
| ChatGPT | Square image |
| Reddit | 4:5 image (Instagram version) or 16:9 video |

## Limits to confirm

The ChatGPT, Reddit and TikTok text limits come from the platforms' help pages and third-party spec guides, and the guides disagree on some numbers. Check each limit in the platform's console before the first ad.

- [OpenAI: Creating ads for ChatGPT](https://help.openai.com/en/articles/20001212-creating-ads-for-chatgpt-ads)
- [Reddit ad specs (AdMake AI)](https://admakeai.com/blog/reddit-ads-specs)
