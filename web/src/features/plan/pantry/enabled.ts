/** Pantry is off unless the build sets VITE_PANTRY=true (the server's PANTRY_ENABLED must match). */
export const PANTRY_ENABLED = import.meta.env.VITE_PANTRY === 'true'
