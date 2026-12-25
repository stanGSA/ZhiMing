// The local grip atlas contains 48 projected poses at 60 Hz. Coins use the
// actual random bits for this throw and are rendered independently of the grip.
const clamp = (n) => Math.min(1, Math.max(0, n));
const ease = (n) => clamp(n) ** 2 * (3 - 2 * clamp(n));
const lerp = (a, b, t) => a + (b - a) * t;

export async function createVessel(host) {
  const [grip, heads, tails] = await Promise.all(
    ["grip", "heads", "tails"].map(async (name) => {
      const image = new Image();
      image.src = "/static/liuyao/" + name + ".webp";
      await image.decode();
      return image;
    }),
  );
  const canvas = document.createElement("canvas");
  canvas.width = 880;
  canvas.height = 636;
  const g = canvas.getContext("2d");
  g.scale(2, 2);
  host.replaceChildren(canvas);

  const shade = g.createRadialGradient(0, 0, 0, 0, 0, 1);
  shade.addColorStop(0, "#050e0acc");
  shade.addColorStop(.62, "#05140f77");
  shade.addColorStop(1, "#06130e00");
  function shadow(x, y, w, h, opacity) {
    g.save();
    g.translate(x, y);
    g.scale(w, h);
    g.globalAlpha *= opacity;
    g.fillStyle = shade;
    g.fillRect(-1, -1, 2, 2);
    g.restore();
  }

  function disk(bit, x, y, radius, pitch, axis, turn, light) {
    const facing = Math.cos(pitch);
    const thickness = radius * .115 * Math.sin(pitch);
    const height = Math.max(.3, Math.abs(facing) * radius);
    g.save();
    g.translate(x, y);
    g.rotate(axis);
    // The edge remains visible even as the disk goes through a quarter turn.
    const rim = g.createLinearGradient(-radius, 0, radius, 0);
    for (const [at, color] of [[0, "#462e18"], [.17, "#d6ad66"], [.39, "#8a6035"],
      [.74, "#4c321a"], [.91, "#93623a"], [1, "#382614"]]) rim.addColorStop(at, color);
    g.fillStyle = rim;
    for (let i = 0; i <= Math.ceil(Math.abs(thickness)); i++) {
      g.beginPath();
      g.ellipse(0, thickness / 2 - i * Math.sign(thickness), radius * .978, height * .977, 0, 0, Math.PI * 2);
      g.fill();
    }
    g.translate(0, -thickness / 2);
    g.scale(radius, height);
    g.rotate(turn);
    const texture = Boolean(bit) !== (facing < 0) ? tails : heads;
    // The square hole has a dark inner wall with a glimpse of the table behind it.
    g.fillStyle = "#2b2717";
    g.fillRect(-.19, -.19, .38, .38);
    g.fillStyle = "#14362c";
    g.fillRect(-.17, -.15, .34, .31);
    g.drawImage(texture, -1, -1, 2, 2);
    g.beginPath();
    g.arc(0, 0, .97, 0, Math.PI * 2);
    g.rect(-.2, -.2, .4, .4);
    g.clip("evenodd");
    const glint = Math.cos(2 * pitch + .7);
    g.fillStyle = "rgba(30, 13, 4, " + clamp(1 - light + .35 * (1 - Math.abs(facing))) + ")";
    g.fillRect(-1, -1, 2, 2);
    const shine = g.createLinearGradient(-1, -.4, 1, .4);
    shine.addColorStop(0, "#ffecb600");
    shine.addColorStop(.5 + glint * .45, "rgba(255, 240, 180, " + light * (.11 + .28 * Math.max(0, glint)) + ")");
    shine.addColorStop(1, "#ffecb600");
    g.fillStyle = shine;
    g.fillRect(-1, -1, 2, 2);
    g.restore();
  }

  // The mouth points away from the viewer. Disks are drawn on the table first,
  // then the grip occludes them until they clear the far edge of the shell.
  const landing = [[104, 59, -.23], [220, 50, .06], [336, 61, .27]];
  let previous = null;
  function paint(coins, ms) {
    g.clearRect(0, 0, 440, 318);
    const shake = Math.sin(ms * .041) * Math.sin(Math.PI * clamp(ms / 300));
    const tilt = ease((ms - 145) / 184) - ease((ms - 551) / 230);
    const frame = Math.min(47, Math.max(0, Math.round(ms * .06)));
    shadow(224 + 10 * shake, 222 - 15 * tilt, 123, 106, .74 - .15 * tilt);
    shadow(124 + 12 * shake, 266, 60, 85, .57);
    shadow(316 + 12 * shake, 266, 60, 85, .57);
    if (previous && ms < 125) {
      g.globalAlpha = 1 - ease(ms / 125);
      landing.forEach(([x, y, a], i) => {
        shadow(x + 3, y + 6, 56, 45, .94);
        disk(previous[i], x, y, 45, .54, 0, a, 1);
      });
      g.globalAlpha = 1;
    }

    if (coins) {
      const moving = [];
      for (const i of [0, 2, 1]) {
        const t = clamp((ms - [225, 475, 350][i]) / 455);
        if (!t) continue;
        const [endX, endY, turn] = landing[i];
        const travel = 1 - (1 - t) ** 1.62;
        const exit = ease(t / .44);
        const x = lerp(222 + 4 * (i - 1), endX, ease((t - .105) / .68));
        const fall = clamp(t / .68);
        const rebound = clamp((t - .68) / .22);
        const settle = clamp((t - .90) / .10);
        const bounce = 30 * rebound * (1 - rebound) + 7 * settle * (1 - settle);
        const floor = lerp(145, endY, 1 - (1 - t) ** 3);
        const height = 14 * Math.sin(fall * Math.PI) + bounce;
        const y = Math.max(46, floor - height * .72);
        const r = lerp(24, 45, ease((t - .08) / .55));
        const flip = ease((t - .15) / .62);
        const pitch = lerp(4.22, .54, flip) + .29 * Math.sin((t - .68) * 31) * (1 - rebound) * fall;
        const axis = (i === 0 ? -1 : 1) * (1.41 * (1 - ease((t - .17) / .48)) + .1 * Math.sin(8 * t) * (1 - t));
        const spin = turn + (i === 2 ? -1 : 1) * (1.48 + i * .4) * (1 - travel);
        shadow(x + 3, floor + 6, r * (1.24 + height * .015), r * .99, exit * (.94 - height * .038));
        moving.push([coins[i], x, y, r, pitch, axis, spin, .24 + .76 * exit]);
      }
      for (const args of moving) disk(...args);
    }
    g.drawImage(grip, frame % 6 * 660, Math.floor(frame / 6) * 390 + 1, 660, 388, 0, 58, 440, 260);
  }

  paint(null, 0);
  return {
    reset() {
      previous = null;
      paint(null, 0);
    },
    roll(coins, reduced, valid) {
      const start = performance.now();
      return new Promise((resolve) => {
        function draw(now) {
          if (!valid()) return resolve();
          const ms = now - start;
          if (!reduced) paint(coins, ms);
          if (ms < (reduced ? 240 : 930)) return requestAnimationFrame(draw);
          if (reduced) paint(coins, 930);
          previous = coins;
          resolve();
        }
        requestAnimationFrame(draw);
      });
    },
  };
}
