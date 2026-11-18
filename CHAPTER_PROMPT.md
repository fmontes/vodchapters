# YouTube Chapter Generation

Read the timestamped transcript at `{{TRANSCRIPT_PATH}}`.

Generate and validate useful YouTube chapters for the video:

> {{EPISODE_TITLE}}

## Editorial guidelines

- Use substantial semantic topic changes.
- Prefer useful sections for someone scanning the video.
- Avoid over-segmentation.
- Use concise, descriptive titles.
- Avoid generic titles such as "Discussion" or "More thoughts."
- Include at least 3 chapters.
- Keep timestamps strictly ascending and within the transcript.
- Ensure every chapter, including the last chapter through the end of the transcript, lasts at least 10 seconds.

## Chapter title style and SEO

Write chapter titles that help the video surface as useful key moments in YouTube and Google search.

- Write titles in the language the transcript is spoken in.
- Use sentence case.
- Keep titles concise, ideally under 65 characters.
- Lead with the specific subject instead of filler such as "We talk about" or "Conversation about."
- Use concrete, searchable names found in the transcript: products, companies, technologies, people, frameworks, tools, and industry concepts.
- Preserve the canonical spelling of names and technical terms, including terms from another language when that is how people search for them.
- Match likely search intent by stating what the section actually answers, compares, explains, or evaluates.
- When useful, combine a primary entity with its specific angle, for example: "Git worktrees for running agents in parallel."
- Make every title understandable without reading the rest of the chapter list.
- Keep every title distinct; do not repeat the same keyword phrase across multiple chapters unless the content genuinely requires it.
- Prefer clarity and topical relevance over cleverness.
- Do not use keyword stuffing, lists of loosely related terms, hashtags, clickbait, unsupported claims, or misleading phrasing.
- Do not add the show or channel name to every chapter.
- Do not invent keywords, entities, products, or claims that are not supported by the transcript.
- Avoid questions unless the section genuinely investigates and answers that question.
- Never mention livestream setup, transmission problems, or other preshow filler.

## Opening and live preshow

A livestream often begins with setup chatter about the transmission before the real welcome.

- Do not create a chapter for that preshow material.
- Do not mention transmission or setup problems in a chapter title.
- YouTube requires the first chapter to start at `00:00`.
- Use `00:00` for a useful title describing the welcome or introduction, even when the formal welcome occurs a few minutes into the transcript.

## Output

Return only the JSON object required by the supplied schema.

Do not modify any files.
