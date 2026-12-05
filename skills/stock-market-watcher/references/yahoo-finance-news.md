# Yahoo Finance News Source

The stock watcher uses Yahoo Finance as its **only news-discovery source**. It
searches the public Yahoo Finance search endpoint:

- Endpoint: <https://query1.finance.yahoo.com/v1/finance/search>
- Website: <https://finance.yahoo.com/>

For each selected daily price move, the script searches Yahoo Finance using the
ticker and move date, then the ticker alone. If neither query yields an article
within three days, it also searches the company name with and without the date,
and then searches ticker and company with each of the surrounding six dates,
stopping early when a near-date candidate is found. Search terms are keywords,
not an archive date filter: the endpoint may return only recent items and does
not establish access to Yahoo Finance's complete historical archive. The script
returns only candidates published within three calendar days of the move. If
none are found, it provides date-bounded historical discovery queries for a
permitted web search. Network errors and rate limits stop or constrain the
search rather than being bypassed.

When that search finds no suitable article, the agent should use a permitted
web-search tool with `site:finance.yahoo.com`, ticker or company, relevant
events and dates, widening the search beyond nearby dates as necessary to
discover additional Yahoo Finance articles. Open each relevant article and
read its full accessible text before summarizing; do not rely on its headline
or search snippet when the article body is available. Verify the article's
source, publication date, and company or sector context before using it. A
direct cause-and-effect relationship to a particular move is not required for
an article to provide relevant context. Attribute forecasts, estimates, and
opinions to their source. Summarize substantive details that are actually
available without adding generic caveats about access or whether an article
explains the entire move. If only a search-result excerpt is available, use
only details supported by that excerpt; omit the item if there is no
substantive information to summarize. Do not bypass access restrictions. A
later article cannot cause an earlier move, though it may provide retrospective
context.

In the final report, consolidate every CLI- or web-discovered context article
and its summary under the matching dated heading in the top-moves section. Do
not leave the article solely in a separate news section. Remove a "no news
found" note from any move for which relevant company or sector context was
found, even if the CLI itself returned no candidate. Use a no-news note only
when the searches found no suitable context.

Yahoo Finance's results may link to articles written by other publishers. The
watcher does not search those publishers or another news aggregator; it keeps
the publisher name and article URL supplied with Yahoo Finance's result for
attribution and reporting. Articles are associated with the price snapshot
for the move date. News timing or topic is context, not proof that an article caused a price
change.

The implementation normalizes Yahoo Finance's current and legacy news result
shapes, including title, URL, publication time, publisher, summary, and related
ticker symbols. Network failures and empty results are reported distinctly.
When the full article has been read, summarize it even if Yahoo did not supply
a separate snippet. A headline or distant article alone is not enough to
support details beyond its text.
