/** The product mark, a six-armed frost star, drawn inline so nothing loads from elsewhere. */
export function Mark() {
  return (
    <svg className="mark" viewBox="0 0 20 20" width="20" height="20" aria-hidden="true" focusable="false">
      <g stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" fill="none">
        <path d="M10 2v16M3.07 6l13.86 8M3.07 14l13.86-8" />
        <path d="M8 3.5 10 5l2-1.5M8 16.5 10 15l2 1.5" />
      </g>
    </svg>
  );
}
