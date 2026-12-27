/**
 * GPU pixel work: layer passes and two-frame transitions. One shared WebGL2 context.
 * Every shader is a pure function of its inputs and seed, so a frame can be drawn in any order.
 */
import type { Pass } from '../fx/registry'
import type { Lut } from '../types'

const VERT = `#version 300 es
in vec2 p; out vec2 v; void main(){ v = p*.5+.5; gl_Position = vec4(p,0.,1.); }`
const HEAD = `#version 300 es
precision highp float; precision highp sampler3D; in vec2 v; out vec4 o;
uniform sampler2D a; uniform sampler2D b; uniform sampler3D lut; uniform vec2 res; uniform vec4 u; uniform float u4;
float h(vec2 q){ return fract(sin(dot(q, vec2(12.9898,78.233)))*43758.5453); }
float vn(vec2 q){ vec2 i=floor(q), f=fract(q); f=f*f*(3.-2.*f); return mix(mix(h(i),h(i+vec2(1,0)),f.x), mix(h(i+vec2(0,1)),h(i+1.),f.x), f.y); }
float luma(vec3 c){ return dot(c, vec3(.2126,.7152,.0722)); }
`
/** px values arrive already scaled to the target size; y is flipped to match canvas coordinates */
const BODY: Record<string, string> = {
  sharpen: `vec2 d=1./res; vec4 c=texture(a,v); o=clamp(c*(1.+4.*u.x)-u.x*(texture(a,v+vec2(d.x,0))+texture(a,v-vec2(d.x,0))+texture(a,v+vec2(0,d.y))+texture(a,v-vec2(0,d.y))),0.,1.); o.a=c.a;`,
  split: `vec2 off=vec2(u.x,-u.y)/res + (v-.5)*u.z/res.x*2.; vec4 r=texture(a,v-off), g=texture(a,v), bb=texture(a,v+off); o=vec4(r.r,g.g,bb.b,max(max(r.a,g.a),bb.a));`,
  key: `vec4 c=texture(a,v); vec3 s=c.a>0.?c.rgb/c.a:c.rgb; float d=s.g-max(s.r,s.b); float k=clamp(1.-d*4.*u.x,0.,1.); s.g=min(s.g, mix(max(s.r,s.b), s.g, k)); o=vec4(s*c.a*k, c.a*k);`,
  dirblur: `vec4 s=vec4(0); for(int i=0;i<24;i++){ float k=float(i)/23.-.5; s+=texture(a,v+vec2(u.x,-u.y)*2.*k/res);} o=s/24.;`,
  radialblur: `vec2 c=vec2(u.y,1.-u.z); vec4 s=vec4(0); for(int i=0;i<24;i++){ float k=1.-u.x*float(i)/23.; s+=texture(a,c+(v-c)*k);} o=s/24.;`,
  dof: `vec2 d=(v-vec2(u.x,1.-u.y))*vec2(res.x/res.y,1.); float amt=smoothstep(u.z*.5, u.z*.5+.35, length(d))*u.w; vec4 s=vec4(0); for(int i=0;i<32;i++){ float r=sqrt((float(i)+.5)/32.), th=float(i)*2.39996; s+=texture(a,v+vec2(cos(th),sin(th))*r*amt/res);} o=s/32.;`,
  distort: `vec2 q=(v-.5)*2.; float r2=dot(q,q); vec2 w=q*(1.+u.x*r2)/(1.+max(u.x,0.)); vec2 t=w*.5+.5; o = (t.x<0.||t.x>1.||t.y<0.||t.y>1.) ? vec4(0) : texture(a,t);`,
  wave: `float s=6.2831/(u.y/100.); vec2 off=vec2(sin(v.y*s+u.z*6.2831)+vn(v*9.+u.z), cos(v.x*s+u.z*6.2831)+vn(v*9.-u.z)-.5)*u.x/res; o=texture(a,v+off);`,
  noise: `vec4 c=texture(a,v); float n=h(floor(v*res)+u.y)-.5; o=vec4(clamp(c.rgb+n*u.x*c.a,0.,1.),c.a);`,
  grain: `vec4 c=texture(a,v); float n=h(floor(v*res/1.5)+u.y)+h(floor(v*res/3.)+u.y*1.7)-1.; float m=1.-abs(luma(c.rgb)*2.-1.)*.6; o=vec4(clamp(c.rgb+n*u.x*.55*m*c.a,0.,1.),c.a);`,
  glitch: `float row=floor(v.y*24.), j=h(vec2(row,u.y)); float dx=j>.72?(h(vec2(row,u.y+7.))-.5)*u.x*.25:0.; vec2 t=vec2(v.x+dx,v.y); float s=u.x*.012*(j>.5?1.:-1.); vec4 g=texture(a,t); o=vec4(texture(a,t+vec2(s,0)).r, g.g, texture(a,t-vec2(s,0)).b, g.a);`,
  damage: `vec4 c=texture(a,v); float k=c.rgb.r; vec3 col=c.rgb; for(int i=0;i<4;i++){ float fi=float(i); float x=h(vec2(fi,u.y)); if(h(vec2(fi+9.,u.y))<u.x) col+=vec3(.5,.48,.42)*smoothstep(1.6/res.x,0.,abs(v.x-x-.004*sin(v.y*20.+fi)))*c.a; } vec2 cell=floor(v*vec2(18.,32.)); if(h(cell+u.y)>1.-u.x*.012){ vec2 f=fract(v*vec2(18.,32.))-.5; col*=smoothstep(.12,.3,length(f)+.12*vn(v*200.)); } col*=1.-u.x*.18*h(vec2(u.y,1.)); o=vec4(clamp(col,0.,c.a),c.a);`,
  rays: `vec2 src=vec2(u.x,1.-u.y); vec4 c=texture(a,v); vec3 s=vec3(0); float decay=1.; for(int i=1;i<=48;i++){ vec2 t=mix(v,src,float(i)/52.); vec3 p=texture(a,t).rgb; s+=max(p-u.w,0.)/(1.-u.w+.001)*decay; decay*=.95; } s*=u.z/12.; o=vec4(c.rgb+s*(1.-c.rgb), max(c.a, clamp(luma(s),0.,1.)));`,
  bloom: `vec4 c=texture(a,v); vec3 s=vec3(0); float w=0.; for(int i=0;i<48;i++){ float r=sqrt((float(i)+.5)/48.), th=float(i)*2.39996; vec3 p=texture(a,v+vec2(cos(th),sin(th))*r*u.z/res).rgb; float g=1.-r*.8; s+=max(p-u.y,0.)/(1.-u.y+.001)*g; w+=g; } s=s/w*u.x*1.8; o=vec4(c.rgb+s*(1.-c.rgb), max(c.a, clamp(luma(s),0.,1.)));`,
  grade: `vec4 c=texture(a,v); vec3 s=c.a>0.?c.rgb/c.a:c.rgb; s=clamp(s*u.z + u.x*(1.-s),0.,1.); s=pow(s, vec3(1./u.y)); o=vec4(s*c.a,c.a);`,
  lut: `vec4 c=texture(a,v); vec3 s=c.a>0.?c.rgb/c.a:c.rgb; vec3 m=texture(lut, s*(u.y-1.)/u.y + .5/u.y).rgb; o=vec4(mix(s,m,u.x)*c.a,c.a);`,
  // transitions: a = outgoing, b = incoming, u.x = progress, u.y = direction
  camera3d: `float t=u.x; float ang=t*3.14159; bool back=t>.5; float th=back?(3.14159-ang):ang; vec2 q=v-.5; q.x*=u.y; float z=1.+q.x*sin(th)/max(.2,cos(th))*.9; float x=q.x/max(.02,cos(th))/max(.2,z); float y=q.y/max(.2,z); x*=u.y; vec2 t2=vec2(x,y)*(1.+.25*sin(ang))+.5; if(t2.x<0.||t2.x>1.||t2.y<0.||t2.y>1.) o=vec4(0,0,0,1); else { o=back?texture(b,t2):texture(a,t2); o.rgb*=1.-.55*sin(th); }`,
  liquid: `float t=u.x, k=sin(t*3.14159); vec2 n=vec2(vn(v*5.+t*3.), vn(v*5.+19.-t*3.))-.5; float m=smoothstep(-.12,.12, t*1.5-.25 - (vn(v*3.+4.)*.6+ (u.y>0.?1.-v.x:v.x)*.4)); o=mix(texture(a,v+n*k*.16), texture(b,v-n*k*.16), m);`,
  particles: `float t=u.x; vec2 cell=floor(v*res/(res.x/60.)); float d=h(cell); float k=clamp((t*1.7-d*.7),0.,1.); vec2 drift=vec2((h(cell+3.)-.5)*.25+u.y*.2, h(cell+5.)*.3)*k; vec4 from=texture(a, v-drift); vec2 f=fract(v*res/(res.x/60.))-.5; float shown=k<.001?1.:smoothstep(.72*(1.-k), .72*(1.-k)-.12, length(f)); vec4 top=from*shown*(1.-k*k); o=top+texture(b,v)*(1.-top.a);`,
}

interface Gl { canvas: HTMLCanvasElement; gl: WebGL2RenderingContext; programs: Map<string, WebGLProgram>; tex: WebGLTexture[]; luts: Map<string, WebGLTexture> }
let shared: Gl | null | undefined
function context(): Gl | null {
  if (shared !== undefined) return shared
  const canvas = document.createElement('canvas'), gl = canvas.getContext('webgl2', { premultipliedAlpha: true, antialias: false })
  if (!gl) return (shared = null)
  canvas.addEventListener('webglcontextlost', () => { shared = undefined })
  const buf = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW)
  return (shared = { canvas, gl, programs: new Map(), tex: [gl.createTexture()!, gl.createTexture()!], luts: new Map() })
}
export const gpuAvailable = () => !!context()
function program(c: Gl, name: string) {
  let p = c.programs.get(name)
  if (p) return p
  const gl = c.gl, make = (type: number, src: string) => { const s = gl.createShader(type)!; gl.shaderSource(s, src); gl.compileShader(s); if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(`${name}: ${gl.getShaderInfoLog(s)}`); return s }
  p = gl.createProgram()!
  gl.attachShader(p, make(gl.VERTEX_SHADER, VERT)); gl.attachShader(p, make(gl.FRAGMENT_SHADER, `${HEAD}void main(){ ${BODY[name]} }`)); gl.bindAttribLocation(p, 0, 'p'); gl.linkProgram(p)
  c.programs.set(name, p)
  return p
}
function run(c: Gl, name: string, inputs: TexImageSource[], w: number, h: number, u: number[], lut?: WebGLTexture) {
  const gl = c.gl, p = program(c, name)
  if (c.canvas.width !== w || c.canvas.height !== h) { c.canvas.width = w; c.canvas.height = h }
  gl.viewport(0, 0, w, h); gl.useProgram(p)
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true)
  inputs.forEach((src, i) => {
    gl.activeTexture(gl.TEXTURE0 + i); gl.bindTexture(gl.TEXTURE_2D, c.tex[i]!)
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, src)
    for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]] as const) gl.texParameteri(gl.TEXTURE_2D, k, v)
  })
  const loc = (n: string) => gl.getUniformLocation(p, n)
  gl.uniform1i(loc('a'), 0); gl.uniform1i(loc('b'), 1); gl.uniform1i(loc('lut'), 2)
  gl.uniform2f(loc('res'), w, h); gl.uniform4f(loc('u'), u[0] ?? 0, u[1] ?? 0, u[2] ?? 0, u[3] ?? 0)
  if (lut) { gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_3D, lut) }
  gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0)
  gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT); gl.drawArrays(gl.TRIANGLES, 0, 3)
  return c.canvas
}
function lutTexture(c: Gl, l: Lut) {
  const key = `${l.id}:${l.data.length}:${l.data.slice(0, 24)}:${l.data.slice(-24)}`
  let t = c.luts.get(key)
  if (t) return t
  const gl = c.gl, bytes = Uint8Array.from(atob(l.data), (x) => x.charCodeAt(0))
  t = gl.createTexture()!
  gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_3D, t)
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false); gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false); gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1)
  gl.texImage3D(gl.TEXTURE_3D, 0, gl.RGB8, l.size, l.size, l.size, 0, gl.RGB, gl.UNSIGNED_BYTE, bytes)
  for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_R, gl.CLAMP_TO_EDGE]] as const) gl.texParameteri(gl.TEXTURE_3D, k, v)
  c.luts.set(key, t)
  return t
}
/** Apply one pass to `target` in place. `unit` converts 400-px-frame values to target pixels. */
export function applyPass(target: CanvasRenderingContext2D, pass: Pass, unit: number, luts: Lut[] | undefined): boolean {
  const c = context()
  if (!c) return false
  const w = target.canvas.width, h = target.canvas.height
  let u: number[], lut: WebGLTexture | undefined
  switch (pass.type) {
    case 'sharpen': u = [pass.amount]; break
    case 'split': u = [pass.dx * unit, pass.dy * unit, pass.radial * unit]; break
    case 'key': u = [pass.strength]; break
    case 'dirblur': u = [pass.x * unit, pass.y * unit]; break
    case 'radialblur': u = [pass.amount, pass.x, pass.y]; break
    case 'dof': u = [pass.x, pass.y, pass.range, pass.blur * unit]; break
    case 'distort': u = [pass.k]; break
    case 'wave': u = [pass.amount * unit, pass.scale, pass.phase]; break
    case 'noise': case 'grain': u = [pass.amount, pass.seed]; break
    case 'glitch': case 'damage': u = [pass.amount, pass.seed]; break
    case 'rays': u = [pass.x, pass.y, pass.strength, pass.threshold]; break
    case 'bloom': u = [pass.strength, pass.threshold, pass.radius * unit]; break
    case 'grade': u = [pass.lift, pass.gamma, pass.gain]; break
    case 'lut': { const l = luts?.find((x) => x.id === pass.id); if (!l) return false; lut = lutTexture(c, l); u = [pass.mix, l.size]; break }
  }
  const out = run(c, pass.type, [target.canvas], w, h, u, lut)
  target.save(); target.setTransform(1, 0, 0, 1, 0, 0); target.globalCompositeOperation = 'copy'; target.filter = 'none'; target.globalAlpha = 1; target.drawImage(out, 0, 0); target.restore()
  return true
}
export function mixFrames(kind: 'camera3d' | 'liquid' | 'particles', from: HTMLCanvasElement, to: HTMLCanvasElement, progress: number, dir: number): HTMLCanvasElement | null {
  const c = context()
  return c ? run(c, kind, [from, to], from.width, from.height, [progress, dir]) : null
}
