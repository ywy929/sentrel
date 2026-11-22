import Markdown from "react-markdown";

const isExternal = (href: string) => /^([a-z][a-z0-9+.-]*:|\/\/)/i.test(href);

/** An answer as Markdown: raw HTML dropped, images never loaded, outside links in a new tab. */
export function Answer({ text }: { text: string }) {
  return (
    <Markdown
      skipHtml
      components={{
        img: ({ alt }) => <span>[image{alt ? `: ${alt}` : ""}]</span>,
        a: ({ href, children }) =>
          href && isExternal(href) ? (
            <a href={href} target="_blank" rel="noopener noreferrer">
              {children}
            </a>
          ) : (
            <a href={href}>{children}</a>
          ),
      }}
    >
      {text}
    </Markdown>
  );
}
