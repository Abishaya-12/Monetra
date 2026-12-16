# Monetra — Design System ("Your Money Has a Heartbeat")

## Concept & Tone
Monetra is a calm, living guardian that protects older adults and their families from small, repeated scam debits. Calm by default; drama only during a real alert. Plain language, generous breathing room, and high-contrast legibility.

## Color Tokens
```yaml
colors:
  violet: "#5B3DF5"
  magenta: "#9B2FD1"
  coral: "#FF6B5E"        # Decorative accent & orb alert glow
  background: "#F5F3FF"
  surface_glass: "rgba(255, 255, 255, 0.84)"
  text: "#1B1638"
  muted: "#5F5A7A"
  alert: "#C92A3A"
  alert_bg: "#FFECEC"
  success: "#16794C"
  success_bg: "#E8F7EF"
```

## Typography
- **Font Family**: `Inter`, system-ui, sans-serif
- **Body Minimum**: `17px` (`1.0625rem`), line-height `1.55`
- **Numbers**: `font-variant-numeric: tabular-nums` on all currency, risk scores, counts, and timestamps.

## Shape, Elevation & Accessibility
- **Card Radius**: `24px` (`--radius-card`)
- **Shadows**: Soft violet-tinted elevation (`0 20px 50px -16px rgba(91, 61, 245, 0.14)`)
- **Tap Targets**: Minimum `48px` height/width on all buttons, inputs, and interactive controls.
- **Focus Rings**: `3px solid #5B3DF5` with `3px` offset on `:focus-visible`.
- **Status**: Never communicated by color alone — always paired with icon and plain text.
- **Reduced Motion**: All orb, coin-drop, and pulse animations pause under `@media (prefers-reduced-motion: reduce)`.

## Signature Elements
1. **Guardian Orb**: Glowing sphere with concentric rings; violet & slowly breathing when safe, coral-red with faster ripples during an alert, plus 1/3, 2/3, 3/3 charge rings during onboarding.
2. **Pulse Line**: Smooth risk-over-time heartbeat SVG with glow, dashed `0.8` threshold, and coral-red spike markers (ready for Chart.js).
3. **Drip Jar**: Glass jar catching falling coin-drops for small suspicious debits, paired with a large running total.
4. **Family Circle**: Two avatars (account holder + trusted family contact) joined by a light thread that illuminates when an alert is sent.
